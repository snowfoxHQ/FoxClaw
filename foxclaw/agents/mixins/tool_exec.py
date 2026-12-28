"""ToolExecMixin:LLM 自主工具选择的分发执行 + 工具调用循环。

从 `foxclaw/agents/base.py` 搬移出来的工具执行相关方法。

实现要点:
- 闸门/执行拆成**模块级函数**(`_guard_tool(agent, ...)`),而不是自调用 `self.xxx`。
  原因:`_dispatch_tool` 一直被单测以 `CognitiveAgent._dispatch_tool(fake_agent, ...)` 的
  方式用 SimpleNamespace 当 self 调用(鸭子类型),自调用新方法会 AttributeError。
- 每个工具调用跑在守护线程里,带单工具硬超时;只读且声明 parallel_safe 的工具同轮并发。
- 会话污点在 worker 线程里只收集、回主线程合并(contextvar 按线程隔离,直接 set 会丢)。
"""
import os
import threading
import time

from ._context import _active_tc, _taint_get, _taint_raise, _untrusted_get, _task_scope
from ...core import settings
from ...core.injection_guard import redact_obj, redact_secrets
from ...skills.observation import screen_capture_request
from typing import Any

MAX_PARALLEL = 4

_DISCOVER_TOOLS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "discover_tools",
        "description": "按需加载感知工具(screen_capture/window_list/ui_tree/ocr)。"
                       "当任务需要查看屏幕、窗口、界面元素或 OCR 时,先调用本工具加载,"
                       "下一轮即可使用对应工具。不需要时不调用。",
        "parameters": {
            "type": "object",
            "properties": {"names": {"type": "array", "items": {"type": "string"},
                                     "description": "要加载的工具名数组"}},
            "required": ["names"],
        },
    },
}


def _tool_timeout() -> float:
    """单工具硬超时(秒),FOXCLAW_TOOL_TIMEOUT 可调;默认 45s。

    值写错不拖垮工具执行(退默认),但会 WARN 一次指出是哪个变量错了 ——
    配置错误会明确报告，不静默退默认。
    """
    v = float(settings.get_safe("FOXCLAW_TOOL_TIMEOUT"))
    return v if v > 0 else 45.0


class _Spawn:
    """把一次工具调用扔进守护线程:超时后工具轮照常继续,不被一个慢工具整轮拖死。

    用 daemon 线程而非 ThreadPoolExecutor:被放弃的慢调用不会在解释器退出时阻塞进程
    (线程杀不掉,但至少不挡收尾)。
    """

    __slots__ = ("done", "box", "thread")

    def __init__(self, fn):
        import contextvars
        from ...core.call_status import bind_collector, current_collector, reset_collector
        self.done = threading.Event()
        self.box: dict = {}
        # 裸 threading.Thread 不继承 contextvars:复制调用线程上下文(含任务 TaskContext、
        # 污点、调用状态收集器等),工具内的 _active_tc / 收集器 / 探测证据回写才可用。
        _col = current_collector()
        _ctx = contextvars.copy_context()

        def _run():
            def _call():
                tok = bind_collector(_col)[1] if _col is not None else None
                try:
                    self.box["v"] = fn()
                except BaseException as e:
                    self.box["e"] = e
                finally:
                    if tok is not None:
                        reset_collector(tok)
            try:
                _ctx.run(_call)
            finally:
                self.done.set()

        self.thread = threading.Thread(target=_run, daemon=True, name="sf-tool")
        self.thread.start()

    def wait(self, timeout: float):
        """返回 (是否按时完成, 结果);超时 (False, None),异常在主线程重抛。"""
        if not self.done.wait(timeout):
            return False, None
        if "e" in self.box:
            raise self.box["e"]
        return True, self.box.get("v")


def _guard_tool(agent, name: str, args: dict):
    """跑权限管线,返回 (提前结束文本 | None, 能力标签 dict)。

    动作级安全阀(真正的兜底,不指望 prompt 隔离挡住弱模型):
      ① per-tool deny 闸(kill-switch);
      ② 未知工具 → 不执行;
      ③ **四阶段权限管线**(统一 PolicyGate,底层 permission.evaluate):按能力分级裁决 allow/ask/deny——
         只读放行;写/发送/不可逆/外部副作用/未声明的新工具 → **人在回路(HITL)**,只出草稿不自动执行;
      ④ 个人数据外发否决留到执行阶段(需要 query 才能判定)。
    纯函数式、无副作用,因此并发调度前可在主线程一次性裁决完。
    """
    import types as _types
    from ...core import tools as _tools
    from ...core import injection_guard as _ig
    from ...skills import permission as _perm
    if _tools.is_tool_denied(name):
        return f"(工具 {name} 已被策略禁用,未执行)", {}
    _reg = _tools.default_registry()
    if not _reg.has(name):
        return f"(未知工具 {name},未执行)", {}
    _errs = _reg.validate_args(name, args or {})
    if _errs:
        agent._think(content=f"工具 {name} 入参校验失败: {'; '.join(_errs)[:120]}",
                     node_type="tool_intent", conf=0.9)
        return (f"(工具 {name} 入参不合法: {'; '.join(_errs)}。"
                f"请按工具声明修正参数后重试。)"), {}
    cap = _tools.tool_capability(name)
    if name == "desktop_act":
        return _guard_desktop_act(agent, args or {}, cap)
    _schema = _reg.param_schema(name)
    _req = set(_schema.get("required") or [])
    _params = {k: {"required": k in _req, "type": v.get("type")}
               for k, v in (_schema.get("properties") or {}).items()
               if isinstance(v, dict)}
    spec = _types.SimpleNamespace(id=f"tool:{name}", params=_params, **cap)
    _taint = _taint_get(agent)
    if _untrusted_get(agent):
        _taint = max(_taint, _ig.TAINT_PERSONAL)
    _gate = getattr(agent, "_caps", None)
    _gate = _gate.get("policy_gate") if _gate is not None else None
    if _gate is not None:
        decision = _gate.check_action(spec, args or {}, confirmed=False,
                                      taint_level=_taint,
                                      taint_threshold=_ig.TAINT_PERSONAL).raw
        if decision is None:
            return f"(工具 {name} 被权限策略拒绝:无动作评估器(fail-closed),未执行)", cap
    else:
        decision = _perm.evaluate(spec, args or {}, confirmed=False,
                                  taint_level=_taint,
                                  taint_threshold=_ig.TAINT_PERSONAL)
    if decision.decision == "deny":
        return f"(工具 {name} 被权限策略拒绝:{decision.reason},未执行)", cap
    if decision.decision == "ask":
        agent._think(content=f"工具 {name} 需用户确认({decision.reason}),已暂停执行",
                     node_type="decision", conf=0.9)
        return (f"(工具 {name} 属于需确认的动作:{decision.reason}。按安全策略我不会自动执行——"
                f"这类涉及发送/转账/删除/修改/对外调用的红线动作只能由你亲自确认后进行;"
                f"我可以先把要做的操作拟成草稿供你审。"), cap
    return None, cap


def _guard_desktop_act(agent, args: dict, cap: dict):
    """desktop_act 的具体动作授权只在能力层裁决;此处不重复过 PolicyGate。"""
    return None, cap


# 感知工具 → observe 边界调用参数(source, sensitivity)。与 __init__ 装配的
# partial(observe, ...) 能力签名一致:cap(source=..., scope="full", sensitivity=...)。
_OBSERVE_SOURCE = {
    "screen_capture": ("screen", "sensitive"),
    "window_list": ("windows", "private"),
    "ui_tree": ("uia", "sensitive"),
    "ocr": ("ocr", "sensitive"),
}

_DESKTOP_READ_ACTIONS = {"clipboard:read", "file:read"}

# 桌面动作 → 不可信数据来源名(与 core.injection_guard 的来源分级对齐)。
_UNTRUSTED_SOURCE_FOR = {
    "ui": "uia", "file": "file", "clipboard": "clipboard",
    "window": "windows", "shell": "shell",
}
# 系统生成的可信元数据:执行状态/错误码/决策关联 ID 不作外部包装。
_TRUSTED_RESULT_KEYS = frozenset({
    "ok", "denied", "blocked", "available", "level", "reason", "error",
    "decision_id", "execution_backend", "execution_warning", "action",
    "count", "source", "wrapped", "taint", "confirm_nonce",
    "confirm_expires_at", "nonce_reject", "plan_reject",
})


def _untrusted_source_for(action: str) -> str:
    prefix = (action or "").split(":", 1)[0]
    return _UNTRUSTED_SOURCE_FOR.get(prefix, prefix)


def _has_external_text(value) -> bool:
    """数值/布尔不能承载指令;字符串及其嵌套结构才需要隔离。"""
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, dict):
        return any(_has_external_text(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_external_text(v) for v in value)
    return False


def _wrap_external_fields(res: dict, source: str) -> tuple[dict, bool]:
    """只包装外部字符串字段,保留可信元数据与原有 JSON 键结构。"""
    import json
    from ...core import injection_guard as _ig
    if not isinstance(res, dict):
        return res, False
    out, changed = {}, False
    for key, value in res.items():
        if key in _TRUSTED_RESULT_KEYS or not _has_external_text(value):
            out[key] = value
            continue
        out[key] = _ig.wrap_untrusted(
            json.dumps(value, ensure_ascii=False, default=str), source=source)
        changed = True
    return out, changed


def _caps_of(agent):
    caps = getattr(agent, "_caps", None)
    return caps if caps is not None else {}


_TAKEOVER_HANDOFF_TEXT = (
    "(人类已接管桌面：检测到物理键鼠输入，Agent 已立即放手停止桌面操控。"
    "不要重试或改用其他桌面动作；请向用户说明当前进度，等待用户显式确认后再恢复。)")


def _takeover_state(agent):
    """登记当前工具循环为桌面操控 owner，使物理输入监控覆盖整个任务而不只是单次动作。"""
    rt = _caps_of(agent).get("cua_runtime")
    owner = object()
    if rt is not None and hasattr(rt, "register_owner"):
        try:
            rt.register_owner(owner)
        except Exception:
            rt = None
    return rt, owner


def _takeover_release(state) -> None:
    rt, owner = state
    if rt is not None and hasattr(rt, "unregister_owner"):
        try:
            rt.unregister_owner(owner)
        except Exception:
            pass


def _taken_over(agent) -> bool:
    rt = _caps_of(agent).get("cua_runtime")
    if rt is None:
        return False
    try:
        fn = getattr(rt, "is_taken_over", None)
        if callable(fn):
            return bool(fn())
        tk = getattr(rt, "takeover", None)
        return bool(tk.is_cancelled()) if tk is not None else False
    except Exception:
        return False


def _invoke_observe_tool(agent, name: str, args: dict, _raise) -> str:
    """感知工具:经统一 observe 边界取屏/取窗口/取元素树/取 OCR,结果已 wrap_untrusted。"""
    cap = _caps_of(agent).get(name)
    if cap is None:
        return f"(工具 {name} 的能力未装配,未执行)"
    source, sensitivity = _OBSERVE_SOURCE[name]
    scope, perceive_kwargs = "full", {}
    a = args or {}
    delta = bool(a.get("delta", False))
    delta_target = ""
    if name == "screen_capture":
        scope, perceive_kwargs, err = screen_capture_request(
            a.get("region"), a.get("target", ""))
        if err:
            return f"(工具 {name} 参数无效:{err},未执行)"
    elif name == "ui_tree" and a.get("target"):
        delta_target = str(a.get("target", "")).strip()
        scope = f"window:{delta_target}"
        perceive_kwargs = {"target": delta_target}
    try:
        import asyncio
        res = asyncio.run(cap(source=source, scope=scope, sensitivity=sensitivity,
                              perceive_kwargs=perceive_kwargs, delta=delta,
                              delta_target=delta_target))
    except Exception as e:
        return f"(工具 {name} 执行异常:{type(e).__name__})"
    if not getattr(res, "allowed", False):
        return f"(工具 {name} 未获观察授权:{getattr(res, 'reason', '')},未执行)"
    _raise(getattr(res, "taint", 0))
    return getattr(res, "wrapped", "")


def _invoke_desktop_act(agent, args: dict, _raise, inherited_taint: int = 0) -> str:
    """操作工具:经桌面授权边界执行(写动作须 confirmed,否则能力层 fail-closed)。"""
    from ...core import injection_guard as _ig
    cap = _caps_of(agent).get("desktop_act")
    if cap is None:
        return "(工具 desktop_act 的能力未装配,未执行)"
    action = str((args or {}).get("action", "")).strip()
    if not action:
        return "(工具 desktop_act 缺少必填参数 action,未执行)"
    if _taken_over(agent):
        return _TAKEOVER_HANDOFF_TEXT
    inner = (args or {}).get("args") or {}
    try:
        import asyncio
        import json
        # 能力层二次裁决也带上同一污点。worker 线程不继承 contextvar,
        # 必须用主线程算好的 inherited_taint,否则污点在此处丢失。
        _taint = max(_taint_get(agent), inherited_taint)
        if _untrusted_get(agent):
            _taint = max(_taint, _ig.TAINT_PERSONAL)
        res = asyncio.run(cap(action=action, args=inner, confirmed=False,
                              taint_level=_taint,
                              taint_threshold=_ig.TAINT_PERSONAL,
                              session=str(getattr(agent, "_session_id", "") or "")))
    except Exception as e:
        return f"(工具 desktop_act 执行异常:{type(e).__name__})"
    if not isinstance(res, dict):
        return f"(工具 desktop_act 返回异常结果:{type(res).__name__})"
    if res.get("code") == "user_takeover":
        return _TAKEOVER_HANDOFF_TEXT
    if res.get("denied") and res.get("level") == "confirm" and res.get("confirm_nonce"):
        # 批量 plan:prepare 的待确认动作是 execute(带 plan_id/ops),不是 prepare 本身;
        # 否则用户确认后会重发 prepare,永远到不了执行阶段。
        _register_desktop_pending(
            res.get("pending_action") or action,
            res.get("pending_args") or inner,
            res)
        # 确认码只交给用户(随任务返回体),不放进模型上下文
        return (f"(桌面操作「{action}」需要用户确认后才会执行:{res.get('reason') or '写操作'}。"
                f"执行落点:blocked。已生成待确认项交给用户,我不会自行执行;"
                f"用户确认前不要说它已经完成。)")
    if res.get("denied") or not res.get("ok"):
        # 语义通道探测失败是**能力证据**(ui:locate 找不到元素/ui:click
        # 定位失败),落进 TaskContext 供 Visual 降级裁决;授权拒绝不是探测,不落账。
        if not res.get("denied") and action in ("ui:locate", "ui:click"):
            _record_probe_evidence(agent, action, res)
        return (f"(工具 desktop_act 被权限策略拒绝或失败:"
                f"{res.get('reason') or res.get('error') or '未知原因'},"
                f"执行落点:{res.get('execution_backend') or 'blocked'},未执行)")
    # 探测成功同样是证据(ui:locate/ui:tree 类)
    if action in ("ui:locate", "ui:tree"):
        _record_probe_evidence(agent, action, res)
    source = _untrusted_source_for(action)
    if action in _DESKTOP_READ_ACTIONS:
        # 读动作整体是外部数据(既有语义):返回值本身全部包装。
        _raise(_ig.taint_level(source))
        return _ig.wrap_untrusted(json.dumps(res, ensure_ascii=False, default=str),
                                  source=source)
    # 非读动作:控件名/页面值等外部字符串按来源包装,系统状态与错误码保持可信。
    # 保留原 dict 键与 JSON 结构,Agent 既有解析方式不变。
    wrapped, has_external = _wrap_external_fields(res, source)
    if has_external:
        _raise(_ig.taint_level(source))
    return json.dumps(wrapped, ensure_ascii=False, default=str)


def _record_probe_evidence(agent, action: str, res: dict) -> None:
    """把语义通道(UIA)探测结果落进当前任务的 TaskContext(fail-safe)。

    只认**能力探测结果**(元素找到/找不到),授权拒绝不是探测、绝不落账——
    "没授权"不能当降级理由。
    """
    from ...core import channel_policy as _chan
    tc = _active_tc.get()
    if tc is None:
        return
    ok = bool(res.get("ok"))
    detail = str(res.get("error") or res.get("name") or res.get("root") or "")
    _chan.record_probe(tc, "semantic", ok, detail)
    from ._context import _evidence_add
    _evidence_add(agent, {
        "tool": "desktop_act", "kind": "uia",
        "status": "verified" if ok else "unverified",
        "reason": detail, "evidence": [],
    })


def _register_desktop_pending(action: str, args: dict, res: dict) -> None:
    """把待确认的桌面写动作登记到本任务收集器,由 run_task 放进 pending_action 返回。"""
    from ...core.call_status import current_collector
    from ...skills.desktop import desktop_action_spec
    col = current_collector()
    if col is None:
        return
    spec = desktop_action_spec(action)
    col.add_pending({
        "kind": "desktop",
        "action": action,
        "args": dict(args or {}),
        "message": res.get("reason", ""),
        "confirm_nonce": res.get("confirm_nonce", ""),
        "confirm_expires_at": res.get("confirm_expires_at", 0.0),
        "critical": bool(spec.destructive or spec.external),
        "decision_id": res.get("decision_id", ""),
        "hint": ("确认后 POST /api/desktop/act {action, args, confirmed: true, confirm_nonce} 执行;"
                 "确认码 5 分钟内有效、只能用一次,args 必须原样回传"),
    })


def _invoke_tool(agent, name: str, args: dict, taint_sink: list | None = None,
                 inherited_taint: int = 0) -> str:
    """执行工具本体,返回回注模型的文本。

    taint_sink 非空 = 当前在 worker 线程:会话污点在 contextvar 里按线程隔离,
    直接 `_taint_raise` 会写进线程自己的副本然后丢失 → 先收集,交调用方在主线程合并。
    """
    from ...core import injection_guard as _ig

    def _raise(level: int) -> None:
        if taint_sink is not None:
            taint_sink.append(level)
        else:
            _taint_raise(agent, level)

    try:
        if name == "discover_tools":
            from ...core.tools import default_registry
            reg = default_registry()
            want = (args or {}).get("names") or []
            if not isinstance(want, list):
                return "(discover_tools 参数 names 必须是数组,未加载任何工具)"
            available = set(reg.on_demand_names())
            picked = [n for n in want if isinstance(n, str) and n in available]
            if not picked:
                return (f"(discover_tools 未加载工具:没有可用的按需工具。"
                        f"可用清单: {', '.join(sorted(available))})")
            seen = getattr(agent, "_discovered_tools", None)
            if seen is None:
                seen = set()
                agent._discovered_tools = seen
            seen.update(picked)
            return (f"已加载工具: {', '.join(picked)}。下一轮可直接调用。")
        if name == "recall_memory":
            q = str((args or {}).get("query", "")).strip()
            try:
                top_k = max(1, min(20, int((args or {}).get("top_k", 5))))
            except Exception:
                top_k = 5
            res = agent._recall_memory(q, top_k=top_k) if q else []
            if not res:
                # 只读工具成功执行但无命中 → 显式 EMPTY 标记(与失败文本区分,
                # _settle/verify 按常量识别,步骤照常落盘,业务结果如实为空)
                from ...core.tools import EMPTY_RESULT_MARKER
                return EMPTY_RESULT_MARKER
            lines = "\n".join(f"- {r.get('content', '')}" for r in res[:top_k])
            _raise(_ig.taint_level("memory"))
            return "【召回的相关记忆】\n" + _ig.wrap_untrusted(lines, source="memory")
        if name in _OBSERVE_SOURCE:
            return _invoke_observe_tool(agent, name, args, _raise)
        if name == "desktop_act":
            return _invoke_desktop_act(agent, args, _raise, inherited_taint)
    except Exception as e:
        return f"(工具 {name} 执行异常:{type(e).__name__})"
    return f"(未知工具 {name},未执行)"


def _timeout_text(name: str) -> str:
    return (f"(工具 {name} 超过 {_tool_timeout():.0f}s 未返回,已跳过本次调用。"
            f"请如实告知用户这一步没完成,不要编造结果。)")


def _merge_taint(agent, sink: list) -> None:
    for lvl in sink:
        try:
            _taint_raise(agent, lvl)
        except Exception:
            pass


def _context_taint(agent) -> int:
    """主线程读会话污点(含不可信来源抬升),交给 worker 线程继承。"""
    from ...core import injection_guard as _ig
    level = _taint_get(agent)
    if _untrusted_get(agent):
        level = max(level, _ig.TAINT_PERSONAL)
    return level


def _guard_resume_claim(agent, phase: str) -> None:
    """工具执行前确认恢复租约仍有效;失效由 Agent 侧抛 ResumeClaimLostError。"""
    checker = getattr(agent, "_check_resume_claim", None)
    if callable(checker):
        checker(phase, heartbeat=True)


def _exec_guarded(agent, name: str, args: dict) -> str:
    """已过闸门的单个工具:带超时执行 + 主线程合并污点。"""
    _guard_resume_claim(agent, "tool_execute")
    sink: list = []
    inherited = _context_taint(agent)
    sp = _Spawn(lambda: _invoke_tool(agent, name, args, sink, inherited))
    try:
        ok, out = sp.wait(_tool_timeout())
    except Exception as e:
        return f"(工具 {name} 执行异常:{type(e).__name__})"
    if not ok:
        return _timeout_text(name)
    _merge_taint(agent, sink)
    return out


def _run_tools_batch(agent, calls: list, states: list | None = None) -> list:
    """按能力调度一批 tool_calls,返回与 calls **同序**的结果文本。

    只读 + 显式声明 parallel_safe + 全部过闸 → 并发(典型:同轮多个 recall_memory
    调用,不再一个等一个);其余(写/发送/需确认/未声明)一律串行,避免同一批里
    副作用动作互相覆盖 HITL 裁决。

    states(可选出参)= 与 calls 同序的阶段履历:[{tool, stage}],
    阶段取 rejected(闸门未放行)/failed(异常/超时)/succeeded(已执行)。
    """
    def _note(i: int, stage: str) -> None:
        if states is not None:
            while len(states) <= i:
                states.append({})
            states[i] = {"tool": calls[i].get("name", ""), "stage": stage}

    plans = []
    for c in calls:
        n = c.get("name", "")
        a = c.get("args") or {}
        early, cap = _guard_tool(agent, n, a)
        plans.append((n, a, early, cap))
    parallel = (len(plans) > 1 and len(plans) <= MAX_PARALLEL
                and all(p[2] is None and p[3].get("parallel_safe") for p in plans))
    if not parallel:
        out = []
        for i, p in enumerate(plans):
            if p[2] is not None:
                out.append(p[2])
                _note(i, "rejected")
                continue
            _guard_resume_claim(agent, "tool_execute")
            _disp = getattr(agent, "_dispatch_tool", None)
            r = _disp(p[0], p[1]) if callable(_disp) else _exec_guarded(agent, p[0], p[1])
            out.append(r)
            _note(i, "failed" if str(r).startswith("(") else "succeeded")
        return out
    for _n, _a, _early, _cap in plans:
        if _early is None:
            _guard_resume_claim(agent, "tool_execute")
    spawns = []
    inherited = _context_taint(agent)
    for n, a, _early, _cap in plans:
        sink: list = []
        spawns.append((n, _Spawn(lambda n=n, a=a, s=sink: _invoke_tool(agent, n, a, s, inherited)), sink))
    started = time.monotonic()
    timeout = _tool_timeout()
    out = []
    for i, (n, sp, sink) in enumerate(spawns):
        left = max(0.0, timeout - (time.monotonic() - started))
        try:
            ok, val = sp.wait(left)
        except Exception as e:
            out.append(f"(工具 {n} 执行异常:{type(e).__name__})")
            _note(i, "failed")
            continue
        if not ok:
            out.append(_timeout_text(n))
            _note(i, "failed")
            continue
        _merge_taint(agent, sink)
        out.append(val)
        _note(i, "succeeded")
    return out


_STEP_RESULT_MAX = 4000


def _step_scope() -> str:
    """步骤指纹的任务归属维度:任务谱系根 id(续跑沿用原始 task_id)。"""
    try:
        return str(_task_scope.get() or "")
    except Exception:
        return ""


def _step_key(name: str, args: dict, scope: str = "") -> str:
    """步骤指纹:同名 + 同参(与字典序无关)+ 任务归属 = 同一步。"""
    import hashlib
    import json
    scope = str(scope or "")
    payload_obj = {"scope": scope, "args": args or {}} if scope else (args or {})
    try:
        payload = json.dumps(payload_obj, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        payload = repr(payload_obj)
    return f"{name}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}"


def _step_ok(result: str) -> bool:
    """这一步是否值得记进 checkpoint(只有「真的做成了」的步才可复用)。

    工具失败/超时/需确认/未执行的回注文本全部以 "(" 开头(见 _guard_tool/_timeout_text/
    _invoke_tool 的兜底),据此判定;复用它们等于把一次失败当成已完成,绝不能干。

    _settle 的记账判定已改为**结构化失败结论**(failure_policy 的 kind +
    verify 的三态),不再依赖本函数的文本约定;本函数保留给 checkpoint 回放匹配与
    测试,逐步退场。
    """
    r = (result or "").strip()
    return bool(r) and not r.startswith("(")


_FILE_ARTIFACT_ACTIONS = {"file:write": "file", "file:append": "file",
                          "file:delete": "file_deleted"}


def _record_artifact(agent, args: dict) -> None:
    """把已核验的文件写/删落进 TaskContext 产物引用(fail-safe)。

    产物引用是 Finish Gate 的检查对象——必须是**执行并核验通过**的步骤,不是模型
    声明; Gate 在任务终局据它做结构检查(文件存在/非空/已删除)。
    """
    tc = _active_tc.get()
    if tc is None:
        return
    try:
        action = str((args or {}).get("action", ""))
        kind = _FILE_ARTIFACT_ACTIONS.get(action)
        if kind is None:
            return
        inner = args.get("args") if isinstance(args.get("args"), dict) else {}
        ref = str(inner.get("path") or args.get("path") or "")
        if not ref:
            return
        tc.add_artifact(kind, ref)
    except Exception:
        pass


def _record_step(agent, call: dict, result: str,
                 result_status: str = "NON_EMPTY") -> None:
    """把一个已完成的工具步骤写进 recovery 日志(fail-safe:异常一律吞掉)。

    result_status():NON_EMPTY=正常命中;EMPTY=只读工具
    成功执行但结果为空——执行状态与业务结果分离,空召回是有效信息,必须与
    工具失败在证据层面区分开。
    落盘前对 args/result 过 `redact_secrets`:recovery 日志会被回放读回,长期留在
    `{data_dir}/recovery/` 下,而工具参数里经常出现 token/密钥(如鉴权类 CLI、带 key 的
    HTTP 请求)。`_step_key` 仍用**未脱敏**的 args 计算,否则同一步骤的 key 前后不一致,
    缓存去重和回放对不上。
    """
    rec = getattr(agent, "_recovery", None)
    tid = getattr(agent, "_session_id", "") or ""
    if rec is None or not tid:
        return
    try:
        text = redact_secrets(result or "")
        scope = _step_scope()
        rec.record_step(tid, {
            "kind": "tool",
            "name": call.get("name", ""),
            "result_status": result_status,
            "task_scope": scope,
            "key": _step_key(call.get("name", ""), call.get("args") or {}, scope),
            "args": redact_obj(call.get("args") or {}),
            "result": text[:_STEP_RESULT_MAX],
            "truncated": len(result or "") > _STEP_RESULT_MAX,
        })
    except Exception:
        pass


def _apply_failure_policy(agent, call: dict, result: str) -> tuple[str, str]:
    """按策略表决定「这次失败怎么处理」,返回 (回注文本, 失败类型)。

    · 只读工具遇到超时/网络/异常 → **自动重试一次**(读操作重复执行无副作用);
    · 写/发送/支付类一律不重试(重试 = 可能重复扣款/重复发消息),交人;
    · 其余(未配置/参数错/红线)只注入动作提示,不重试。
    重试只是把「要不要再来一次」从模型手里拿走,并不隐瞒失败:两次都失败时文本里
    仍写明未完成。
    """
    from ...core import failure_policy as _policy
    from ...core import tools as _tools
    name = call.get("name", "")
    cap = _tools.tool_capability(name)
    d = _policy.decide(result, tool=name, capability=cap, attempt=1)
    if d.action == _policy.RETRY:
        try:
            retry = _run_tools_batch(agent, [call])[0]
        except Exception:
            retry = result
        d2 = _policy.decide(retry, tool=name, capability=cap, attempt=2)
        return _policy.annotate(retry, d2), d2.kind
    return _policy.annotate(result, d), d.kind


def _settle(agent, call: dict, result: str, report: dict | None = None) -> str:
    """一个工具步的收尾:核验 → 记账证据 → 只把「真的可用」的步写进 checkpoint。

    EMPTY 分支:只读工具返回 EMPTY_RESULT_MARKER =
    执行成功但结果为空——不走失败策略(重试/注记都会把它当失败处理),核验按
    VERIFIED 通过,步骤带 result_status="EMPTY" 照常落盘(空召回是有效信息);
    非只读工具出现该标记按失败处理(防御:标记只应由只读工具产生)。
    返回回注给模型的最终文本(失败时附动作提示,成功时原样返回)。
    """
    from ...core import tools as _tools
    from ...core import verify as _verify
    from ...core import failure_policy as _fpol
    from ._context import _evidence_add
    name = call.get("name", "")
    args = call.get("args") or {}
    cap = _tools.tool_capability(name)
    is_empty = (result or "").strip() == _tools.EMPTY_RESULT_MARKER
    if is_empty and not cap.get("read_only"):
        result = f"(工具 {name} 返回空结果标记但非只读,按失败处理)"
        is_empty = False
    if is_empty:
        text = result  # 标记文本本身自描述,原样回注模型
        kind = None
    else:
        text, kind = _apply_failure_policy(agent, call, result)
    try:
        v = _verify.verify(name, args, result, cap)
        note = _verify.note_for_model(v, read_only=bool(cap.get("read_only")))
        if note:
            text = f"{text}\n{note}"
        _evidence_add(agent, {
            "tool": name, "kind": kind, "status": v.status,
            "result_status": "EMPTY" if is_empty else "NON_EMPTY",
            "reason": v.reason, "evidence": [e.to_dict() for e in v.evidence],
        })
        # 核验通过的文件写/删 → 产物引用落 TaskContext
        # (只认 VERIFIED,不认模型声明;Gate 终局据此做结构检查)
        if v.status == _verify.VERIFIED:
            _record_artifact(agent, args)
        # 记账判定改为结构化失败结论:failure_policy 的 kind(OK=无失败)+
        # verify 三态(FAILED 不记),不再依赖「文本以 ( 开头」的字符串约定
        # (_step_ok 保留给 checkpoint 回放匹配)。
        if v.status != _verify.FAILED and (kind == _fpol.OK or is_empty):
            _record_step(agent, call, result,
                         result_status="EMPTY" if is_empty else "NON_EMPTY")
        if report is not None:
            report["verified"] = v.status
            report["kind"] = kind
    except Exception:
        pass
    return text


def _run_tool_calls(agent, calls: list, states: list | None = None) -> list:
    """执行一批 tool_calls,并按断点续跑语义处理(返回与 calls 同序的结果文本):
      · 命中 `_resume_steps` 里的同指纹步骤 → 复用上次结果,不再执行(断连/崩溃后重跑不重复);
      · 其余照常执行(只读并发 / 写串行,单工具带超时);
      · 每个结果过一遍失败策略表(只读可重试一次)+ 后置核验,证据挂到会话槽。

    states(可选出参)= 与 calls 同序的阶段履历,额外填 verified(核验结论)。
    """
    from ._context import _resume_steps
    _guard_resume_claim(agent, "tool_batch")
    cache = _resume_steps.get() or {}
    scope = _step_scope()
    out: list = [None] * len(calls)
    todo: list = []
    for i, c in enumerate(calls):
        hit = cache.get(_step_key(c.get("name", ""), c.get("args") or {}, scope))
        if isinstance(hit, dict) and isinstance(hit.get("result"), str):
            out[i] = (f"(断点续跑:{c.get('name', '')} 这一步此前已完成,"
                      f"以下为上次的结果,不必重做)\n{hit['result']}")
            if states is not None:
                while len(states) <= i:
                    states.append({})
                states[i] = {"tool": c.get("name", ""), "stage": "succeeded",
                             "verified": "RESUMED"}
        else:
            todo.append(i)
    if todo:
        sub_states: list = []
        results = _run_tools_batch(agent, [calls[i] for i in todo], states=sub_states)
        for k, (i, r) in enumerate(zip(todo, results)):
            report: dict = {}
            out[i] = _settle(agent, calls[i], r, report=report)
            if states is not None:
                while len(states) <= i:
                    states.append({})
                st = dict(sub_states[k]) if k < len(sub_states) else {
                    "tool": calls[i].get("name", "")}
                st["verified"] = report.get("verified", "")
                states[i] = st
    return out


class ToolReply:
    """工具循环结果。

    state:REAL/FALLBACK(正常完成)/DEGRADED(请求异常,text 为显式失败话术)。
    调用方拿到本对象即视为最终结果;只有 None 才允许回退关键词增强链 ——
    「调用失败」与「能力不支持」必须分开,否则异常被静默降级成关键词假装正常。
    tool_trace:六阶段履历(requested / executed / succeeded / rejected / failed / verified)。
    """
    __slots__ = ("text", "state", "tool_trace")

    def __init__(self, text: str = "", state: str = "", tool_trace=None):
        self.text = text
        self.state = state
        self.tool_trace = tool_trace or []


class ToolExecMixin:
    AGENT_ID: str
    router: Any
    system_prompt: str
    def _guard_tool(self, name: str, args: dict):
        return _guard_tool(self, name, args)

    def _invoke_tool(self, name: str, args: dict, taint_sink: list | None = None) -> str:
        return _invoke_tool(self, name, args, taint_sink)

    def _exec_guarded(self, name: str, args: dict) -> str:
        return _exec_guarded(self, name, args)

    def _dispatch_tool(self, name: str, args: dict) -> str:
        """执行一个被 LLM 选中的工具,返回结果文本(注回模型)。"""
        early, _cap = _guard_tool(self, name, args)
        if early is not None:
            return early
        return _exec_guarded(self, name, args)

    def _run_tools(self, calls: list) -> list:
        return _run_tools_batch(self, calls)

    def _reply_with_tools(self, task: str, messages: list, stop_event=None, max_rounds: int = 4):
        """工具循环入口：登记桌面操控 owner，结束时释放自动物理输入监控。"""
        state = _takeover_state(self)
        try:
            return ToolExecMixin._reply_with_tools_impl(
                self, task, messages, stop_event=stop_event, max_rounds=max_rounds)
        finally:
            _takeover_release(state)

    def _reply_with_tools_impl(self, task: str, messages: list, stop_event=None, max_rounds: int = 4):
        """LLM 自主工具调用循环(取代'调 LLM 前用关键词猜要不要联网/召回')。

        返回 ToolReply(text, state, tool_trace);None 表示「不具备工具路径」
        (provider 不支持 / 无 schema / 空回答 / stop),上层回退关键词增强链。

        每轮 call_tools 持独立 CallStatus 并注册到本任务收集器:
        调用异常 = DEGRADED → 显式失败话术,**不回退关键词、不冒充成功**;
        能力不支持 = UNSUPPORTED → 才允许回退。工具轮非流式,最终文本由上层 chunk 输出。
        """
        from ...core import tools as _tools
        from ...core.call_status import (
            CallStatus, DEGRADED, FALLBACK, REAL, current_collector,
        )
        if not self.router.supports_tools():
            return None
        reg = _tools.default_registry()
        tier = os.environ.get("FOXCLAW_TOOL_TIER", "all").strip().lower()
        if tier not in ("all", "core"):
            tier = "all"
        self._discovered_tools = set()
        col = current_collector()

        def _active_schemas() -> list[dict]:
            out = reg.schemas(tier="core") if tier == "core" else reg.schemas()
            if tier == "core":
                out = out + [_DISCOVER_TOOLS_SCHEMA] + reg.schemas(
                    names=sorted(self._discovered_tools))
            return out

        def _round(conv_, **kw):
            st = CallStatus()
            if col is not None:
                col.add(st)
            res = self.router.call_tools(self.system_prompt, conv_, _active_schemas(),
                                         agent_id=self.AGENT_ID, status=st, **kw)
            return st, res

        def _fail(err: str) -> "ToolReply":
            # DEGRADED:保留失败语义。上层见到本对象即视为最终结果,不再走关键词链
            if col is not None:
                col.add_trace(trace)
            return ToolReply(text=(f"【工具调用失败】模型工具轮请求异常"
                                   f"({err.split(':')[0]}),本次任务未完成,"
                                   f"请稍后重试或改用直接对话。"),
                             state=DEGRADED, tool_trace=trace)

        trace: list = []
        state = REAL
        conv = list(messages)
        for rnd in range(max_rounds):
            _compact = getattr(self, "_compact_context", None)
            if _compact is not None:
                try:
                    conv = _compact(conv, "tool_loop",
                                    reserved_tokens=reg.schema_tokens(_active_schemas()))
                except TypeError:
                    # 兼容未升级签名的 _compact_context(测试替身/旧子类)
                    conv = _compact(conv, "tool_loop")
            if stop_event is not None and stop_event.is_set():
                return None
            st, res = _round(conv)
            if not res.get("supported"):
                return None
            if res.get("error"):
                trace.append({"stage": "failed", "round": rnd, "error": res["error"]})
                return _fail(res["error"])
            if st.state == FALLBACK:
                state = FALLBACK
            calls = res.get("tool_calls") or []
            if not calls:
                text = res.get("text") or ""
                if not text:
                    return None   # 空回答视同无有效工具路径,允许回退关键词链
                if col is not None:
                    col.add_trace(trace)
                return ToolReply(text=text, state=state, tool_trace=trace)
            trace.append({"stage": "requested", "round": rnd,
                          "tools": [c.get("name", "") for c in calls]})
            conv.append(res["assistant_msg"])
            steps: list = []
            results = _run_tool_calls(self, calls, states=steps)
            trace.append({"stage": "executed", "round": rnd, "steps": steps})
            for c, result in zip(calls, results):
                conv.append(self.router.format_tool_result(c, result))
        st, final = _round(conv, tool_choice="none")
        if not final.get("supported"):
            return None
        if final.get("error"):
            trace.append({"stage": "failed", "round": "final", "error": final["error"]})
            return _fail(final["error"])
        if st.state == FALLBACK:
            state = FALLBACK
        text = final.get("text") or ""
        if not text:
            return None
        if col is not None:
            col.add_trace(trace)
        return ToolReply(text=text, state=state, tool_trace=trace)
