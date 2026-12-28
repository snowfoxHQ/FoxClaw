"""FoxClaw — 桌面操作意图授权边界 (Desktop Operation Authorization · 扩展)。

桌面操控动作(键鼠/窗口/剪贴板/shell/文件)与 browser 一样，不直接执行
desktop_service.act，先经 check_action 归一化意图 + 授权，deny/confirm 未放行
一律 fail-closed 拒绝。意图映射(desktop.* 域级)在模块 import 时注入共享 canonicalizer。
"""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

from .intent import register as _register_intent

# desktop action(category:sub) → (side_effect, external, destructive)。未知 action 宁紧勿松。
_DESKTOP_ACTION_META ={
"mouse:move":("write",False ,False ),
"mouse:click":("write",False ,False ),
"mouse:right_click":("write",False ,False ),
"mouse:double_click":("write",False ,False ),
"mouse:drag":("write",False ,False ),
"mouse:scroll":("write",False ,False ),
"keyboard:type":("write",False ,False ),
"keyboard:press":("write",False ,False ),
"keyboard:hotkey":("write",False ,False ),
"window:focus":("write",False ,False ),
"window:close":("write",False ,True ),
"window:minimize":("write",False ,False ),
"window:maximize":("write",False ,False ),
"window:restore":("write",False ,False ),
"window:move":("write",False ,False ),
"window:resize":("write",False ,False ),
"clipboard:read":("read",False ,False ),
"clipboard:write":("write",False ,False ),
"shell:run":("write",True ,True ),
"file:read":("read",False ,False ),
"file:write":("write",False ,False ),
"file:delete":("write",False ,True ),
# UI Automation：对元素的精确操控（比坐标点击更可靠）。均 write（触发/改值有副作用）。
"ui:invoke":("write",False ,False ),
"ui:set_value":("write",False ,False ),
"ui:select":("write",False ,False ),
"ui:toggle":("write",False ,False ),
"ui:expand":("write",False ,False ),
"ui:collapse":("write",False ,False ),
"ui:click":("write",False ,False ),
# UI Automation 只读探测:定位元素/读取元素树,不改变系统状态。
"ui:locate":("read",False ,False ),
"ui:tree":("read",False ,False ),
# 批量 UIA 操作:整批参数作为一次动作授权/确认(批内不产生豁免)。
"ui:batch":("write",False ,False ),
# 批量计划两阶段:prepare 只锁定不执行;execute 的副作用由锁定集内的动作决定,
# 在 desktop_act 内以 broker 校验后逐条走 act,不经本表授权(此处仅让 guard 放行)。
"plan:prepare":("read",False ,False ),
"plan:execute":("read",False ,False ),
}

# 域级 intent(domain=desktop, action=category)供 desktop.shell / desktop.file 等域级 deny；
# 精确 read/write 区分用 id 级规则(desktop:clipboard:write)。effect 与 side_effect 严格一致。
for _action ,(_se ,_ex ,_dst )in _DESKTOP_ACTION_META .items ():
    _register_intent (f"desktop:{_action }","desktop",_action .split (":")[0 ],effect =_se )


def desktop_action_spec (action :str )->SimpleNamespace :
    side_effect ,external ,destructive =_DESKTOP_ACTION_META .get (action ,("write",False ,True ))
    # arg_passthrough:桌面动作参数即操作本体,且已按完整参数在本边界完成授权;
    # Serve 契约必须携带同一参数(声明式白名单只用于技能参数)。
    return SimpleNamespace (id =f"desktop:{action }",kind ="desktop",side_effect =side_effect ,
    destructive =destructive ,external =external ,read_only =None ,
    trust_level =None ,params ={},arg_passthrough =True )


_TAKEOVER_REASON = "用户已接管桌面（检测到键鼠输入），Agent 须立即放手；需用户显式确认后才能恢复"
_CONTROL_PREFIXES = ("mouse:", "keyboard:", "window:", "ui:")


def _is_control_action(action: str) -> bool:
    """是否属于键鼠/窗口/UI 操控动作；只读探测与 shell/文件等不算。"""
    a = str(action or "")
    if not a.startswith(_CONTROL_PREFIXES):
        return False
    return desktop_action_spec(a).side_effect != "read"


def _takeover_of(takeover_guard):
    if takeover_guard is None:
        return None
    try:
        guard = takeover_guard() if callable(takeover_guard) else takeover_guard
    except Exception:
        return None
    if guard is None:
        return None
    return guard


def _guard_taken_over(guard) -> bool:
    if guard is None:
        return False
    try:
        fn = getattr(guard, "is_taken_over", None)
        return bool(fn()) if callable(fn) else False
    except Exception:
        return True


def _takeover_blocked() -> dict:
    return {"ok": False, "denied": True, "level": "blocked",
            "code": "user_takeover", "reason": _TAKEOVER_REASON,
            "execution_backend": "blocked"}


def _guard_action_context(guard, mode: str) -> Any:
    if guard is None:
        return nullcontext(True)
    fn = getattr(guard, "action_context", None)
    if callable(fn):
        try:
            return fn(mode)
        except Exception:
            return nullcontext(False)
    return nullcontext(True)


def _channel_guard (plan ,probes ,action :str )->dict |None :
    """执行前确定性校验:声明了非 Visual 首选时,Visual 动作必须有降级证据。

    这是 Runtime 决策点,不是授权:deny/confirm 仍由 PolicyGate 先行、独立裁决;
    无声明(默认)时本守卫不干预,行为与改前一致。见 core/channel_policy。
    """
    from ..core import channel_policy as _chan
    why =_chan .visual_gate (plan ,probes ,action )
    if not why :
        return None
    return {"ok":False ,"denied":True ,"reason":why ,"level":"blocked",
    "channel_guard":True ,"execution_backend":"blocked"}


def _active_task_ctx ():
    """读当前任务的 TaskContext(contextvar;HTTP 直连路径无任务上下文 → None,守卫不干预)。
    """
    try :
        from ..core .execution_context import _active_tc
        return _active_tc .get ()
    except Exception :
        return None


def _tc_plan ()->dict :
    tc =_active_task_ctx ()
    try :
        return tc .channel_plan if tc is not None else {}
    except Exception :
        return {}


def _tc_probes ()->list :
    tc =_active_task_ctx ()
    try :
        return (tc .to_dict ().get ("channel_probes")or [])if tc is not None else []
    except Exception :
        return []


async def desktop_act (policy_gate ,act ,action ,args ,rules =None ,confirmed =False ,
confirms =None ,confirm_nonce :str ="",session :str ="",
executor =None ,plans =None ,taint_level :int =0 ,taint_threshold :int =0 ,
require_confirm :bool =False ,mode :str ="" ,takeover_guard =None )->dict :
    """桌面动作授权边界。

    confirms(ConfirmationBroker)注入时,「已确认」不再信任调用方自报的布尔值:
      · 写动作首次调用 → check_action 返回 confirm → 签发一次性 nonce
        (绑定 动作 + 参数指纹 + 有效期,默认 300s)随拒绝结果返回;
      · 再次调用须带 confirmed=true **且** 该 nonce,consume 校验通过才视为已确认;
        nonce 缺失 / 过期 / 已用 / 参数被改 → 一律按未确认处理(fail-closed)。
    确认必须来自本次操作，且不可重复使用。
    nonce 证明调用方已看到本次待确认操作，
    用户在回路通过界面或渠道完成；高危操作另有默认拒绝规则。

    confirms=None 时由调用方直接提供确认结果。
    """
    args =args or {}
    _guard = _takeover_of(takeover_guard)
    if _guard_taken_over(_guard):
        return _takeover_blocked()
    if mode :
        from ..desktop.cua_modes import enforce as _mode_enforce
        _me =_mode_enforce (mode ,action ,args )
        if not _me .get ("allowed"):
            return {"ok":False ,"denied":True ,"level":"blocked" ,"mode":mode ,
                    "mode_blocked":True ,"reason":_me .get ("reason","运行模式拒绝执行") ,
                    "execution_backend":"blocked"}
    if action in ("plan:prepare", "plan:execute"):
        if mode == "dry_run":
            return {"ok": True, "dry_run": True, "executed": False, "mode": mode,
                    "action": action, "args": dict(args),
                    "execution_backend": "dry_run"}
        if plans is None or confirms is None:
            return {"ok": False, "denied": True,
                    "error": "批量计划需要锁定服务与确认服务(fail-closed)"}
        plan_action = str(args.get("plan_action") or args.get("action") or "")
        ops = args.get("ops") or []
        if not isinstance(ops, list):
            return {"ok": False, "error": "ops 必须是数组"}
        if action == "plan:prepare":
            if plan_action not in _DESKTOP_ACTION_META:
                return {"ok": False, "error": f"未知的计划动作: {plan_action}"}
            r = plans.issue(session, plan_action, ops)
            if not r.get("ok"):
                return {"ok": False, "denied": True, "error": r.get("error")}
            # plan_id 只锁定"这批操作是什么",不证明用户批准;批准凭证另签一次性 nonce。
            # nonce 绑定 plan_id + 动作 + 整批 ops,改任一参数即指纹失配。
            pending_args = {"plan_action": plan_action, "plan_id": r["plan_id"], "ops": ops}
            ch = confirms.issue(session, "plan:execute", pending_args)
            r.update({
                "level": "confirm",
                "reason": f"批量 {plan_action} 共 {r['op_count']} 项,需确认后执行",
                "execution_backend": "blocked",
                "denied": True,
                "confirm_nonce": ch["nonce"],
                "confirm_expires_at": ch["expires_at"],
                # 工具层据此登记待确认项:用户回传的是 execute,不是 prepare。
                "pending_action": "plan:execute",
                "pending_args": pending_args,
            })
            return r
        plan_id = str(args.get("plan_id") or "")
        execute_args = {"plan_action": plan_action, "plan_id": plan_id, "ops": ops}
        # 用户确认凭证优先:自报 confirmed 不足以放行,必须持有效 nonce;
        # nonce 与计划锁是独立两道门禁,通过 nonce 不能替代 plan 锁定校验。
        if not confirmed:
            return {"ok": False, "denied": True, "level": "confirm",
                    "reason": "批量执行需用户确认(confirmed=true + confirm_nonce)",
                    "execution_backend": "blocked"}
        ok_n, why_n = confirms.consume(
            session, confirm_nonce, action="plan:execute", args=execute_args)
        if not ok_n:
            return {"ok": False, "denied": True, "level": "blocked",
                    "nonce_reject": why_n, "execution_backend": "blocked"}
        ok, why = plans.consume(session, plan_id, plan_action, ops)
        if not ok:
            return {"ok": False, "denied": True, "level": "blocked",
                    "plan_reject": why, "execution_backend": "blocked"}
        # 逐条仍经 policy_gate 独立裁决:整批确认不概括放行 ask/deny,
        # 默认拒绝的 shell/删除不因计划而执行;任一失败如实回报,不回滚。
        one_spec = desktop_action_spec(plan_action)
        results = []
        _plan_control = _is_control_action(plan_action)
        for op in ops:
            op_args = op if isinstance(op, dict) else {}
            if mode:
                from ..desktop.cua_modes import enforce as _mode_enforce
                _om = _mode_enforce(mode, plan_action, op_args)
                if not _om.get("allowed"):
                    results.append({"ok": False, "denied": True, "level": "blocked",
                                    "mode": mode, "mode_blocked": True,
                                    "reason": _om.get("reason", "运行模式拒绝执行")})
                    continue
            if _guard_taken_over(_guard):
                out = _takeover_blocked()
                out.update({"results": results, "plan_id": plan_id})
                return out
            _gate_kw = {"rules": rules, "confirmed": False}
            try:
                import inspect as _inspect
                _params = _inspect.signature(policy_gate.check_action).parameters
                if "taint_level" in _params:
                    _gate_kw["taint_level"] = taint_level
                if "taint_threshold" in _params:
                    _gate_kw["taint_threshold"] = taint_threshold
            except (TypeError, ValueError):
                pass
            v = policy_gate.check_action(one_spec, op_args, **_gate_kw)
            _effective_level = v.level
            if _effective_level == "confirm":
                _raw = getattr(v, "raw", None)
                if getattr(_raw, "reason_code", "") == "SIDE_EFFECT_CONFIRM":
                    # 用户已用一次性 nonce 确认整批锁定操作；常规写副作用不再重复询问，
                    # 显式 ask 规则/外部调用/高危 destructive 仍由 PolicyGate 独立拦下。
                    _effective_level = "allow"
            if _effective_level in ("deny", "confirm", "ask"):
                results.append({"ok": False, "denied": True, "level": _effective_level,
                                "reason": v.reason, "decision_id": v.decision_id})
                continue
            if _plan_control and _guard is not None:
                ctx = _guard_action_context(_guard, mode)
                with ctx as _allowed:
                    if not _allowed:
                        out = _takeover_blocked()
                        out.update({"results": results, "plan_id": plan_id})
                        return out
                    one = await act(plan_action, op_args)
            else:
                one = await act(plan_action, op_args)
            r = dict(one) if isinstance(one, dict) else {"ok": True, "data": one}
            r["decision_id"] = v.decision_id
            results.append(r)
        return {"ok": all(bool(r.get("ok")) for r in results),
                "plan_id": plan_id, "results": results,
                "execution_backend": "local"}
    spec =desktop_action_spec (action )
    nonce_reject =""
    if confirms is not None and confirmed :
        ok ,why =confirms .consume (session ,confirm_nonce ,action =spec .id ,args =args )
        if not ok :
            confirmed =False
            nonce_reject =why
    verdict =policy_gate .check_action (spec ,args ,rules =rules ,confirmed =confirmed ,
    taint_level =taint_level ,taint_threshold =taint_threshold )
    if verdict .level =="deny":
        out ={"ok":False ,"denied":True ,"reason":verdict .reason ,
        "level":verdict .level ,"decision_id":verdict .decision_id ,
        "execution_backend":"blocked"}
        if nonce_reject :
            out ["nonce_reject"]=nonce_reject
        return out
    if mode == "dry_run":
        return {"ok": True, "dry_run": True, "executed": False, "mode": mode,
                "would_execute": verdict.level == "allow",
                "requires_confirmation": verdict.level == "confirm",
                "action": action, "args": dict(args),
                "decision_id": verdict.decision_id,
                "execution_backend": "dry_run"}
    if require_confirm and not confirmed :
        if nonce_reject :
            return {"ok":False ,"denied":True ,"level":"blocked" ,
            "reason":"确认凭证无效" ,"nonce_reject":nonce_reject ,
            "decision_id":verdict .decision_id ,"execution_backend":"blocked"}
        out ={"ok":False ,"denied":True ,"level":"confirm" ,
        "reason":"该动作要求用户确认" ,"decision_id":verdict .decision_id ,
        "execution_backend":"blocked"}
        if confirms is not None :
            ch =confirms .issue (session ,spec .id ,args )
            out ["confirm_nonce"]=ch ["nonce"]
            out ["confirm_expires_at"]=ch ["expires_at"]
        return out
        # 授权之后、执行之前的 Runtime 侧确定性校验:声明了非 Visual
        # 首选时,Visual 动作必须有探测降级证据(声明制——无声明不干预)。
    _chan_guard =_channel_guard (_tc_plan (),_tc_probes (),action )
    if _chan_guard is not None :
        _chan_guard ["decision_id"]=verdict .decision_id
        return _chan_guard
    route =(executor .route (spec )if executor is not None
    and spec .side_effect !="read"else None )
    if route is not None and route .backend =="blocked":
        return {"ok":False ,"denied":True ,"reason":route .message ,
        "level":"blocked","decision_id":verdict .decision_id ,
        "execution_backend":"blocked"}
    if route is not None and route .backend =="serve":
    # 与技能路径同一语义:确认由 Serve 契约审批承担,不走本地 nonce。
        return executor .submit_action (spec ,args ,decision_id =verdict .decision_id )
    if verdict .level =="confirm":
        out ={"ok":False ,"denied":True ,"reason":verdict .reason ,
        "level":verdict .level ,"decision_id":verdict .decision_id ,
        "execution_backend":"blocked"}
        if confirms is not None :
            ch =confirms .issue (session ,spec .id ,args )
            out ["confirm_nonce"]=ch ["nonce"]
            out ["confirm_expires_at"]=ch ["expires_at"]
        if nonce_reject :
            out ["nonce_reject"]=nonce_reject
        return out
    if _guard_taken_over(_guard):
        out = _takeover_blocked()
        out["decision_id"] = verdict.decision_id
        return out
    if _is_control_action(action) and _guard is not None:
        ctx = _guard_action_context(_guard, mode)
        with ctx as _allowed:
            if not _allowed:
                out = _takeover_blocked()
                out["decision_id"] = verdict.decision_id
                return out
            result = await act (action ,args )
    else:
        result = await act (action ,args )
    result =dict (result )if isinstance (result ,dict )else {"ok":True ,"data":result }
    result ["decision_id"]=verdict .decision_id
    result ["execution_backend"]="local"
    if route is not None and route .degraded :
        result ["execution_warning"]=route .message
    return result


    # 未显式配置或留空时默认拒绝任意 shell 与删文件；none 表示显式解除。
DEFAULT_DESKTOP_DENY =("desktop:shell:*","desktop:file:delete")


def desktop_deny_rules (env_value )->list :
    if env_value is None or not str (env_value ).strip ():
        return list (DEFAULT_DESKTOP_DENY )
    items =[s .strip ()for s in str (env_value ).split (",")if s .strip ()]
    return []if [s .lower ()for s in items ]==["none"]else items
