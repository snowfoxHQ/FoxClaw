"""
CognitiveAgent — 认知增强 Agent 基类
内建 HMR + ThoughtChain + Harness，不需要外部配置
每个 Agent 实例拥有：
  - 独立的 HMR Workspace（记忆隔离）
  - 独立的 ThoughtChain（推理轨迹）
  - 独立的 Harness 实例（策略边界）
  - 共享的 Anthropic LLM 接口
"""

import contextvars
import inspect
import threading
import uuid
from typing import TYPE_CHECKING, Any

from ..core.thought_chain import ThoughtChain, ThoughtNode
from ..core.metrics import METRICS
from ..harness.harness import Harness, HarnessResult

if TYPE_CHECKING:
    from ..core.recovery import RestartRecovery
    from ..core.system_bus import SystemBus
    from ..kernel import ProcessManager
    from ..skills.lifecycle import HookManager
    from ..skills.markdown_skill import MarkdownSkillRegistry

_THINK_LOCK = threading.RLock()

_GATE_UNSET = object()

from .mixins._context import (
    _active_tc,
    _agent_ctx_get,
    _agent_ctx_set,
    _taint_get,
    _taint_raise,
    _taint_reset,
    _untrusted_set,
    _evidence_reset,
    _evidence_take,
    _suppress_memory,
    _act_stream,
    _reasoning_inject,
    _resume_steps,
    _resume_claim,
    _task_scope,
    ResumeClaimLostError,
    HarnessBlockedError,
)
from .mixins.augment import AugmentMixin
from .mixins.llm import LlmMixin, _new_call_status
from .mixins.memory import MemoryMixin
from .mixins.skillbox import SkillBoxMixin
from .mixins.preference import PreferenceMixin
from .mixins.prompt import PromptMixin, KERNEL_PROMPT
from .mixins.tool_exec import ToolExecMixin

__all__ = [
    "CognitiveAgent", "HarnessBlockedError", "KERNEL_PROMPT",
    "_suppress_memory", "_act_stream", "_taint_get", "_taint_raise", "_taint_reset",
    "_resume_status_of", "_count_resumed_hits",
    "_task_subject", "_resume_owner_error",
]

_RESUME_FAILURE_KEYS = ("cache_load_failed", "context_load_failed",
                        "context_resume_failed", "recovery_unavailable",
                        "claim_failed", "claim_rejected", "claim_expired")


def _task_subject(context: dict | None) -> str:
    """请求主体归属：HTTP 路由写入 _request_subject，本机直调回退 local。"""
    return str((context or {}).get("_request_subject") or "").strip() or "local"


def _accepts_keyword(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _resume_owner_error(rec, task_id: str, subject: str) -> tuple:
    """恢复前校验任务存在且主体归属一致 → (error, status, reason)。"""
    if rec is None:
        return "", "", ""
    has_task = getattr(rec, "has_task", None)
    if callable(has_task):
        try:
            exists = bool(has_task(task_id))
        except Exception:
            exists = False
        if not exists:
            return ("resume_task_not_found", "not_found",
                    "恢复目标任务不存在或没有开始记录")
    getter = getattr(rec, "task_subject_of", None)
    if callable(getter):
        try:
            recorded = str(getter(task_id) or "")
        except Exception:
            recorded = ""
        if recorded != (subject or "local"):
            detail = ("任务缺少主体归属记录" if not recorded
                      else "恢复主体与任务归属不一致")
            return "resume_owner_mismatch", "owner_mismatch", detail
    return "", "", ""


def _resume_status_of(requested: bool, cache: dict, hits: int, diag: dict) -> str:
    """恢复响应标签:只描述发生了什么,不改变是否执行/复用。"""
    if not requested:
        return "not_requested"
    for key in ("claim_rejected", "claim_expired", "claim_failed"):
        if (diag or {}).get(key):
            return key
    if any((diag or {}).get(k) for k in _RESUME_FAILURE_KEYS):
        return "failed"
    if not cache:
        return "cache_empty"
    if hits <= 0:
        return "no_hits"
    return "success"


def _count_resumed_hits(tool_trace: list) -> int:
    """统计实际复用步数(来自既有 tool_trace 的 RESUMED 标记,不重跑/不改算法)。"""
    total = 0
    for entry in tool_trace or []:
        if not isinstance(entry, dict) or entry.get("stage") != "executed":
            continue
        for step in entry.get("steps") or []:
            if isinstance(step, dict) and str(step.get("verified") or "") == "RESUMED":
                total += 1
    return total


def _plan_payload(ctx) -> dict | None:
    """从管线 ctx 提取计划负载:{steps, flow, multi_step};没有计划 → None。

    领域管线把计划写 `ctx.plan`(pipeline.stage_plan),主管管线写 `ctx.plan_obj`
    (pipeline.supervisor_stages.sv_plan),两种形态都兼容 → 两条链路都能回显计划。
    纯只读、不抛异常(坏了就当没有计划,不拖垮任务)。
    """
    for attr in ("plan", "plan_obj"):
        p = getattr(ctx, attr, None)
        if p is None:
            continue
        try:
            steps = p.get("steps") if isinstance(p, dict) else getattr(p, "steps", None)
            if not steps:
                continue
            steps = [str(s) for s in steps]
            flow = (p.get("flow", "single") if isinstance(p, dict)
                    else getattr(p, "flow", "single")) or "single"
            multi = (p.get("multi_step") if isinstance(p, dict)
                     else getattr(p, "multi_step", False))
            return {"steps": steps, "flow": flow,
                    "multi_step": bool(multi) or len(steps) > 1}
        except Exception:
            continue
    return None


class CognitiveAgent(AugmentMixin, LlmMixin, MemoryMixin,
                     PreferenceMixin, PromptMixin, ToolExecMixin, SkillBoxMixin):
    """
    所有 Foxclaw Agent 的基类
    子类只需实现：_role_prompt、allowed_tools、run_task
    (system_prompt 由基类统一 = KERNEL_PROMPT 内核前缀 + 子类 _role_prompt 角色职责)
    """

    AGENT_ID: str = "base"
    AGENT_NAME: str = "Base Agent"
    ALLOWED_TOOL_CATEGORIES: set[str] = {"read"}

    md_skills: "MarkdownSkillRegistry"
    hooks: "HookManager"
    _system_bus: "SystemBus"
    _process_manager: "ProcessManager"
    _recovery: "RestartRecovery"

    def __init__(
        self,
        hmr,
        thought_chain: ThoughtChain,
        client=None,
        data_dir: str = "./foxclaw_data",
        shadow_rounds: int = 20,
        router=None,
        spine=None,
        caps=None,
    ):
        self.hmr = hmr
        self.thought_chain = thought_chain
        self.client = client
        if router is None:
            from ..core.model_router import ModelRouter
            router = ModelRouter()
        self.router = router
        self.data_dir = data_dir

        self.harness = Harness(
            agent_id=self.AGENT_ID,
            thought_chain=thought_chain,
            policy_path=f"{data_dir}/policy_{self.AGENT_ID}.yaml",
            shadow_rounds=shadow_rounds,
            spine=spine,
        )
        self.harness.block_on_semantic = not getattr(self, "IS_ROUTER", False)

        self.workspace = hmr.get_workspace(self.AGENT_ID)

        self._ctx_token = uuid.uuid4().hex

        self._caps = caps

    def search_internal(self, query: str, top_k: int = 5):
        """Agent 反向调用内部搜索(HMR记忆 + HKC知识 + Agent态势),只查内部、不联网。
        这是「串连 Agent」双向连通的 Agent→搜索 方向。经注册中枢惰性解析 search_runtime。"""
        caps = getattr(self, "_caps", None)
        rt = caps.get("search_runtime") if caps is not None else None
        if rt is None:
            return None
        return rt.search(query, agent_id=self.AGENT_ID, internal_only=True)

    def available_abilities(self, keys: list | None = None) -> list:
        """证据驱动地查 HKC 的 ACE 能力:哪些的知识覆盖已达标
        (可编译 sufficient=True)、哪些还差(sufficient=False + missing_skills)。

        **只读、informational——不改任何执行**。HKC 未启用/未 vendor → []。coverage 是确定性
        (无 LLM),但对每个能力算一遍图覆盖,故**按需调用**(非热路径)。注:HKC 知识是全局共享
        的(非按 Agent 分区),故各 Agent 看到的能力覆盖一致——这是"当前知识能支撑哪些能力"的
        系统级自省,挂在 Agent 上是"我能取用哪些能力"的语义。"""
        caps = getattr(self, "_caps", None)
        hkc = caps.get("hkc") if caps is not None else None
        if hkc is None or not getattr(hkc, "available", False):
            return []
        client = hkc.client
        try:
            all_keys = list(keys) if keys else list(client.list_abilities())
        except Exception:
            return []
        out = []
        for key in all_keys:
            try:
                ab = client.compile_ability(key)
                out.append({"ability_key": ab.ability_key, "display_name": ab.display_name,
                            "domain": ab.domain, "sufficient": True, "coverage": ab.coverage})
            except Exception as e:
                if hasattr(e, "missing_skills"):
                    out.append({"ability_key": key, "sufficient": False,
                                "coverage": getattr(e, "coverage", {}),
                                "missing_skills": getattr(e, "missing_skills", [])})
        return out

    @property
    def _session_id(self):
        return _agent_ctx_get(self._ctx_token).get("session_id")

    @_session_id.setter
    def _session_id(self, value):
        _agent_ctx_set(self._ctx_token, session_id=value)

    @property
    def _parent_node_id(self):
        return _agent_ctx_get(self._ctx_token).get("parent_node_id")

    @_parent_node_id.setter
    def _parent_node_id(self, value):
        _agent_ctx_set(self._ctx_token, parent_node_id=value)


    def start_session(self, goal: str, entities: list[str] | None = None) -> str:
        """开始一个新任务会话，注册目标基线"""
        self._session_id = f"sess_{uuid.uuid4().hex[:10]}"
        self._parent_node_id = None
        _taint_reset(self)
        _evidence_reset(self)

        self.harness.register_goal(
            goal_text=goal,
            allowed_tool_categories=self.ALLOWED_TOOL_CATEGORIES,
            baseline_entities=set(entities or []),
        )

        goal_node = ThoughtNode.create(
            session_id=self._session_id,
            agent_id=self.AGENT_ID,
            type="goal",
            content=goal,
            conf=1.0,
            entities=entities or [],
        )
        self.thought_chain.add_node(goal_node)
        self.thought_chain.update_harness(goal_node.id, "BASELINE")
        self._parent_node_id = goal_node.id

        return self._session_id


    def _reasoning_result(self, node):
        """经统一 PolicyGate 做推理准入,返回 HarnessResult(与直接 harness.check 逐字一致)。
        gate 经能力中枢惰性解析并缓存;无 gate(standalone/治理场景)则直接 harness.check。"""
        gate: Any = getattr(self, "_gate_cache", _GATE_UNSET)
        if gate is _GATE_UNSET:
            caps = getattr(self, "_caps", None)
            gate = caps.get("policy_gate") if caps is not None else None
            self._gate_cache = gate
        if gate is not None:
            return gate.check_reasoning(self.harness, node).raw
        return self.harness.check(node)

    def _think(
        self,
        content: str,
        node_type="reasoning",
        conf: float = 0.9,
        mem_refs: list[str] | None = None,
        tool_name: str | None = None,
        entities: list[str] | None = None,
        metadata: dict | None = None,
    ) -> tuple[ThoughtNode, HarnessResult]:
        """
        记录一个推理步骤，经过 Harness 校验
        如果 BLOCK，抛出 HarnessBlockedError
        """
        node = ThoughtNode.create(
            session_id=self._session_id or "no_session",
            agent_id=self.AGENT_ID,
            type=node_type,
            content=content,
            conf=conf,
            mem_refs=mem_refs or [],
            parent_ids=[self._parent_node_id] if self._parent_node_id else [],
            tool_name=tool_name,
            entities=entities or [],
            metadata=metadata,
        )
        with _THINK_LOCK:
            self.thought_chain.add_node(node)

        result = self._reasoning_result(node)

        if result.is_blocked:
            raise HarnessBlockedError(result, node)

        if result.is_warned:
            node.conf = max(node.conf - 0.15, 0.1)

        with _THINK_LOCK:
            self._parent_node_id = node.id
        return node, result

    @staticmethod
    def _sanitize_history(history, max_turns: int = 12):
        """清洗前端传来的多轮历史 → 合法 messages:只留 {role∈user/assistant, content:非空str},
        截到最近 max_turns 条。防注入非法角色/超长上下文。"""
        out = []
        for m in (history or [])[-max_turns:]:
            if not isinstance(m, dict):
                continue
            role, content = m.get("role"), m.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                out.append({"role": role, "content": content})
        return out

    def _compact_context(self, messages: list, stage: str = "",
                         reserved_tokens: int = 0) -> list:
        """LLM 调用前的上下文预算闸:超阈值则摘要/截断,任何失败都原样返回。

        历史:`core/compaction.py` 的 Compactor 早已实现(含 tool_calls 原子组切分、
        LLM 摘要→部分摘要→截断三级降级),但**没有任何生产调用点**,实际生效的
        只有 `_sanitize_history` 的「按条数砍到 12 条」——长对话、多工具轮会
        直接把 provider 上下文撑爆。这里补上真实接线。

        预算由 FOXCLAW_CONTEXT_MAX_TOKENS 控制(默认 6000);置 0 可整体关闭。
        """
        import os as _os
        try:
            limit = int(_os.environ.get("FOXCLAW_CONTEXT_MAX_TOKENS", "6000") or 6000)
        except Exception:
            limit = 6000
        if limit <= 0:
            return messages
        try:
            from ..core.compaction import Compactor
            budget = max(256, limit - max(0, reserved_tokens))
            compactor = Compactor(router=getattr(self, "router", None), max_tokens=budget)
            compacted, res = compactor.maybe_compact(messages)
            if res is not None:
                try:
                    self._think(
                        content=(f"上下文压缩[{stage or 'llm'}] {res.method}: "
                                 f"{res.original_count}→{res.compacted_count} 条, "
                                 f"{res.original_tokens}→{res.compacted_tokens} token"
                                 + (f"; {res.note}" if res.note else "")),
                        node_type="reflection", conf=0.7)
                except Exception:
                    pass
            return compacted
        except Exception:
            return messages

    @staticmethod
    def _attachments_context(attachments) -> str:
        """把聊天附件拼成一段给 LLM 的上下文:文本类贴正文、其它降级为「文件名 + 元数据」提示。

        附件正文已在路由层 _sanitize_attachments 清洗(限长/限量);这里再按**不可信数据**隔离:
        附件可能是别人转发的文件,与用户当面对话不是同一信任级别,而手写中文定界符可被正文
        伪造。统一走 wrap_untrusted(随机 nonce 边界 + 破界 defang + 注入特征告警)。"""
        if not attachments:
            return ""
        from ..core.injection_guard import wrap_untrusted
        parts = []
        for a in attachments:
            if not isinstance(a, dict):
                continue
            name = a.get("name") or "文件"
            text = (a.get("text") or "").strip()
            if text:
                block = wrap_untrusted(text, source="attachment")
                parts.append(f"【附件「{name}」内容如下】\n{block}\n【附件「{name}」结束】")
            else:
                mime = a.get("mime") or "未知类型"
                size = a.get("size") or 0
                parts.append(f"【附件「{name}」({mime}, {size} 字节)】用户上传了此文件,"
                             f"但无法提取为可读文本;若需要其内容,请说明并提示用户改用文本/PDF 等可读格式。")
        return "\n\n" + "\n\n".join(parts) if parts else ""

    def stream_reply(self, task: str, stop_event=None, images: list | None = None, history: list | None = None,
                     attachments: list | None = None, on_thinking=None, on_evidence=None):
        """流式直答路径(方案A):对话/问答/分析,不做多步编排(那走 run_task)。同步生成器,
        由端点在线程池迭代成 SSE。stop_event 置位(客户端断连)则提前终止,省 token。
        images(可选)= 多模态图片,随问题发给视觉模型(模型无关,非视觉模型 router 层降级)。
        history(可选)= 前端带来的最近几轮对话 → 拼在当前问题前,让多轮连贯。
        attachments(可选)= 聊天附件 [{name,size,mime,url,text}]:text 为提取正文,拼进问题末尾
          供 LLM 阅读;text 为空的(二进制/图片)降级为「文件名 + 元数据」提示。
        on_thinking(可选)= 推理增量回调。模型的原生 reasoning 与正文内嵌 <think> 块都经此
          出去,由端点作为独立 SSE `thinking` 事件送前端折叠显示;正文 (yield) 仍走净化。
        on_evidence(可选)= 执行证据回调。工具轮的每步核验结论(verified/unverified/failed)
          + 可核对凭据(来源链接、真实存在的文件)在本轮结束时一次性送出,由端点作为
          SSE `evidence` 事件给前端展示 —— 「做成了」这句话从此可以点开看凭什么。

        两条路径(单一决策源之争,见 ):
          ① FOXCLAW_TOOL_USE=1 且 provider 支持 tools 且无图 → **LLM 自主工具循环**(_reply_with_tools),
             最终答案 chunk 输出;联网/召回由模型自己决策,不再靠关键词表。
          ② 否则(默认 / 不支持 tools / 带图)→ **现有关键词增强链 + 真流式**(fallback,行为不变)。"""
        from ..core import tools as _tools
        from ..core import injection_guard as _ig
        from ..core.model_router import _chunk_text
        task = str(task or "")
        # 输入侧内容闸门:只扫用户键入的请求,不扫附件正文(那是用户自己的资料)。
        # 命中直接回固定话术,不把请求送进模型 —— 提示词只能降低概率,这里要确定性。
        _cg = getattr(self.router, "content_guard", None)
        if _cg is not None and _cg.enabled():
            _blocked = _cg.guard_input(task)
            if _blocked.blocked:
                yield _blocked.text
                return
        _evidence_reset(self)
        if attachments:
            ctx = self._attachments_context(attachments)
            if ctx:
                task = task + ctx
        hist = self._sanitize_history(history)
        messages = hist + [{"role": "user", "content": task}]
        parts = []
        used_tools = False
        guarded_out = False
        # 本次直答的调用级状态:工具路径取 ToolReply.state,流式路径由 Router 填充。
        # 记忆准入只看这个对象,不再读 Router 的全局降级标记(并发任务会串扰)。
        _call_st = None

        def _emit_thinking(delta: str) -> None:
            """推理内容的最后一道关:思考也不许带密钥/系统提示原文(与正文同等级净化)。"""
            if not delta or on_thinking is None:
                return
            try:
                if _ig.scan_output(delta):
                    on_thinking("(推理内容已被安全护栏过滤)")
                    return
                delta = _ig.redact_secrets(delta)
            except Exception:
                pass
            try:
                on_thinking(delta)
            except Exception:
                pass

        if _tools.tool_use_enabled() and self.router.supports_tools() and not images:
            try:
                tmsgs = self._ability_augment(task, messages)
                tmsgs = self._skill_augment(task, tmsgs)
                tmsgs = self._pref_augment(tmsgs)
            except Exception:
                tmsgs = messages
            _compact = getattr(self, "_compact_context", None)
            if _compact is not None:
                tmsgs = _compact(tmsgs, "tools")
            try:
                final = self._reply_with_tools(task, tmsgs, stop_event=stop_event)
            except Exception:
                final = None
            if final is not None:
                if isinstance(final, str):
                    # 旧契约(字符串=成功文本)兼容:插件/外部 monkeypatch 不会因此崩
                    from .mixins.tool_exec import ToolReply
                    final = ToolReply(text=final, state="REAL")
                from ..core.call_status import CallStatus, REAL
                _call_st = CallStatus(state=final.state or REAL)
                final, _oiss = _ig.guard_output(final.text, kernel=KERNEL_PROMPT)
                guarded_out = bool(_oiss)
                used_tools = True
                for chunk in _chunk_text(final):
                    if stop_event is not None and stop_event.is_set():
                        break
                    parts.append(chunk)
                    yield chunk
        if not used_tools:
            try:
                messages = self._ability_augment(task, messages)
                messages = self._skill_augment(task, messages)
                messages = self._pref_augment(messages)
            except Exception:
                messages = hist + [{"role": "user", "content": task}]
            _compact = getattr(self, "_compact_context", None)
            if _compact is not None:
                messages = _compact(messages, "chat")
            _tail = ""
            _WIN = 256
            _call_st = _new_call_status()
            for chunk in self.router.stream(self.system_prompt, messages,
                                            agent_id=self.AGENT_ID, stop_event=stop_event,
                                            images=images,
                                            on_thinking=_emit_thinking if on_thinking else None,
                                            status=_call_st):
                _probe = _tail + chunk
                if _ig.scan_output(_probe):
                    guarded_out = True
                    break
                _tail = _probe[-_WIN:]
                parts.append(chunk)
                yield chunk
            if guarded_out:
                _notice = "\n\n(⚠ 已触发输出安全护栏,中断后续内容。)"
                parts.append(_notice)
                yield _notice
        reply = "".join(parts)
        stopped = stop_event is not None and stop_event.is_set()
        if on_evidence is not None:
            try:
                _evs = _evidence_take(self)
                if _evs:
                    on_evidence(_evs)
            except Exception:
                pass
        if reply and not guarded_out and not used_tools and _ig.scan_output(reply, kernel=KERNEL_PROMPT):
            guarded_out = True
        try:
            self._think(content=("流式直答:" + reply)[:500], node_type="reflection", conf=0.8)
        except Exception:
            pass
        try:
            _caps = getattr(self, "_caps", None)
            _spine = _caps.get("event_spine") if _caps is not None else None
            if _spine is not None and reply:
                _spine.publish("chat.completed", {
                    "agent_id": self.AGENT_ID,
                    "task": (task or "")[:120],
                    "reply_chars": len(reply),
                    "guarded": bool(guarded_out),
                }, source=self.AGENT_ID)
        except Exception:
            pass
        from ..core.call_status import DEGRADED, admit_memory
        _degraded = _call_st is not None and _call_st.state == DEGRADED
        if reply and not stopped and not guarded_out and admit_memory(call_status=_call_st):
            try:
                safe_reply = _ig.redact_secrets(reply)
                self._store_memory(f"对话:{task} → {safe_reply}"[:800], mem_type="conversation")
            except Exception:
                pass
            self._maybe_store_preference(task)
        elif _degraded and reply and not stopped:
            try:
                _spine = _caps.get("event_spine") if _caps is not None else None
                if _spine is not None:
                    _spine.publish("chat.degraded", {
                        "agent_id": self.AGENT_ID,
                        "task": (task or "")[:120],
                        "reason": getattr(self.router, "degraded_reason", "")[:200],
                    }, source=self.AGENT_ID)
            except Exception:
                pass


    _recall_topk: int = 5

    def _task_entities(self, task: str) -> list:
        """本任务的基线实体(用于 Harness 目标基线)。领域 Agent 覆盖。"""
        return []

    def _recall_query(self, task: str) -> str:
        """记忆召回查询(领域 Agent 可加前缀,如财务/行程)。默认用原任务。"""
        return task

    def _on_session_started(self, session_id: str, task: str, context: dict) -> None:
        """会话已开、管线未跑:落 task_started(崩溃后才认得出"上次跑到一半")。"""
        rec = getattr(self, "_recovery", None)
        if rec is None:
            return
        try:
            kwargs = dict(task_id=session_id, description=task,
                          session_id=session_id,
                          channel=(context or {}).get("channel", ""))
            if _accepts_keyword(rec.task_started, "subject"):
                kwargs["subject"] = _task_subject(context)
            rec.task_started(**kwargs)
        except Exception:
            pass

    def _on_task_settled(self, session_id: str, status: str) -> None:
        """任务终结:落 task_finished,把该 task 从"进行中"摘掉。

        status= COMPLETED / PARTIAL / FAILED / INTERRUPTED / BLOCKED。
        消费点已核对:RestartRecovery 只把 `in_progress` 当未完成(任何终态值都能摘掉
        "进行中"),`/api/recovery/status` 只读 interrupted 快照,`plan_recovery`
        不看 status —— 无强耦合,故直接承载统一状态,不再折叠成 done/failed。
        """
        rec = getattr(self, "_recovery", None)
        if rec is None:
            return
        try:
            rec.task_finished(session_id, status=status)
        except Exception:
            pass

    def _record_stage(self, session_id: str, stage: str) -> None:
        """管线 stage 级 checkpoint(fail-safe):断连/崩溃后能回答"跑到哪一步"。"""
        rec = getattr(self, "_recovery", None)
        if rec is None or not session_id:
            return
        try:
            rec.record_step(session_id, {"kind": "stage", "name": stage})
        except Exception:
            pass

    def _load_resume_cache(self, task_id: str, diag: dict | None = None) -> dict:
        """装载上次运行已完成的工具步骤 → {步骤指纹: {"name", "result"}}。

        只收「成功且未截断」的步，避免把失败或半份结果当完成复用；diag 只记诊断。
        """
        if diag is None:
            diag = {}
        rec = getattr(self, "_recovery", None)
        if rec is None or not task_id:
            return {}
        cache: dict = {}
        try:
            for st in rec.steps_of(task_id):
                if st.get("kind") != "tool" or not st.get("key") or st.get("truncated"):
                    continue
                res = st.get("result")
                if isinstance(res, str) and res.strip():
                    cache[st["key"]] = {"name": st.get("name", ""), "result": res}
        except Exception as e:
            diag["cache_load_failed"] = f"{type(e).__name__}: {e}"[:200]
            return {}
        if not cache:
            diag["cache_empty"] = True
        return cache

    def _task_context_start(self, session_id: str, task: str,
                            constraints, resume_tid: str = "", channel_plan=None,
                            diag: dict | None = None):
        """创建或从落盘快照恢复 TaskContext；恢复路径不接受调用方新约束，防恢复时放宽约束。"""
        from ..core.task_context import TaskContext
        if diag is None:
            diag = {}
        rec = getattr(self, "_recovery", None)
        if resume_tid and rec is None:
            diag["recovery_unavailable"] = "recovery not attached"
        if resume_tid and rec is not None:
            prev = {}
            try:
                prev = rec.task_state_of(resume_tid)
            except Exception as e:
                diag["context_load_failed"] = f"{type(e).__name__}: {e}"[:200]
            if not prev:
                diag["context_snapshot_empty"] = True
            if prev:
                try:
                    return TaskContext.from_resumed(prev, session_id)
                except Exception as e:
                    diag["context_resume_failed"] = f"{type(e).__name__}: {e}"[:200]
            # 恢复请求缺有效快照：不采用调用方提交的 constraints/channel_plan。
            return TaskContext.create(session_id, task, None)
        return TaskContext.create(session_id, task, constraints, channel_plan=channel_plan)

    def _emit_recovery_process(self, topic: str, payload: dict) -> None:
        """发恢复过程事件;没有 Recovery 附着时静默降级,不影响任务。"""
        rec = getattr(self, "_recovery", None)
        emitter = getattr(rec, "emit_event", None)
        if callable(emitter):
            try:
                emitter(topic, payload, source="recovery")
            except Exception:
                pass

    def _check_resume_claim(self, phase: str, heartbeat: bool = False) -> dict | None:
        """校验当前恢复租约;失效即中止,不回退为新任务。"""
        claim = _resume_claim.get()
        if not claim:
            return None
        rec = getattr(self, "_recovery", None)
        method_name = "heartbeat_resume_claim" if heartbeat else "verify_resume_claim"
        method = getattr(rec, method_name, None)
        ok = False
        subj = str(claim.get("subject") or "")
        if callable(method):
            try:
                if _accepts_keyword(method, "subject"):
                    ok = bool(method(claim["task_id"], claim["lease_token"],
                                     subject=subj))
                else:
                    ok = bool(method(claim["task_id"], claim["lease_token"]))
            except Exception:
                ok = False
        if not ok:
            raise ResumeClaimLostError(claim["task_id"],
                                       f"{phase}: lease invalid or expired")
        return claim

    def _save_task_state(self, session_id: str, tc) -> None:
        """TaskContext 快照落盘(经 recovery 的 JSONL 追加通道,fail-safe)。"""
        rec = getattr(self, "_recovery", None)
        if rec is None or tc is None:
            return
        try:
            rec.record_task_state(session_id, tc.to_dict())
        except Exception:
            pass

    def _cognitive_pipeline(self):
        """本 Agent 的认知管线(v2 ②)。默认 recall→act 两个 stage;领域 Agent 可覆盖以
        插入/替换 stage(后续步骤加 verify/reflect/plan/route/perceive)。缓存一份即可
        (stage 无状态,只操作传入的 ctx)。"""
        pipe = getattr(self, "_pipeline_cache", None)
        if pipe is None:
            from ..pipeline import CognitivePipeline, DEFAULT_STAGES
            pipe = self._pipeline_cache = CognitivePipeline(DEFAULT_STAGES)
        return pipe

    async def run_task(self, task: str, context: dict | None = None, stop_event=None,
                       constraints=None) -> dict:
        """统一任务生命周期:开会话 → [认知管线:recall → act] → 组装返回。
 Harness BLOCK 统一在此兜底为结构化错误。返回
 {"result",...,"session_id","agent","thought_summary", **extra}。
 v2 ②:执行体由 CognitivePipeline 驱动(Step1 抽壳,行为与 模板逐字一致)。

 stop_event(opt-in,与 stream_reply 同一约定):threading/asyncio.Event,置位则让
 认知管线在下一 stage 边界 / reflect 重试前优雅停止;默认 None → 永不停,行为逐字不变。
 中断时返回体带 `"interrupted": True`,result 为已完成 stage 的部分产物。

 断点续跑(opt-in):`context={"_resume_task_id": <上次 task_id>}` → 装载上次已完成
 的工具步骤,命中即复用结果不再重复执行;返回体带 `resumed_from` / `resumed_steps`
 说明续了哪一次、复用了多少步。

 constraints(TaskContext,opt-in):用户明确提出的任务约束,随任务开始写入
 TaskContext 并落盘,创建后不可被模型放宽;恢复路径以已落盘快照为权威。
 HTTP 路径可经 `context={"_constraints": [...]}` 传入(免改本签名)。
 返回体带 `task_context`(任务状态快照)。"""
        return await self._run_task_core(task, context, stop_event=stop_event, on_stage=None,
                                         constraints=constraints)

    @staticmethod
    def _pinned_session(session_id: str, context: dict | None) -> str:
        """【跨请求确认】critical(send/pay/destructive)的一次性确认码绑定会话;
        聊天前端的「确认」是另一个 HTTP 请求重跑本任务——不钉住会话,重跑必
        session_mismatch,确认闭环永远走不通。调用方把稳定 id 放 context['_session_id']
        (聊天前端传聊天会话 id);不给则维持每请求新会话的原行为。
        安全性:钉住会话只是让**已持有的 nonce** 可被消费,nonce 本身绑定动作+参数指纹
        且一次性,拿到 nonce 的前提是收到过待确认响应。"""
        pinned = str((context or {}).get("_session_id") or "").strip()
        return pinned or session_id

    async def _run_task_core(self, task: str, context: dict | None = None,
                             stop_event=None, on_stage=None, constraints=None) -> dict:
        """run_task 的执行核心 —— 供同步 `run_task` 与流式 `run_task_stream` **共用**,避免两份
        生命周期逻辑漂移。`on_stage`(D1):逐 stage 进度回调,透传给管线;None=同步路径不回调,
        与改前 run_task 行为逐字一致。"""
        from ..pipeline import PipelineContext
        context = context or {}
        _resume_tid = str(context.get("_resume_task_id") or "").strip()
        _resume_diag: dict = {}
        _subject = _task_subject(context)
        _rec = getattr(self, "_recovery", None)
        _claim = None
        _claim_tok = None
        _claim_subject = ""
        _release_outcome = "failed"

        if _resume_tid:
            _err, _status, _reason = _resume_owner_error(_rec, _resume_tid, _subject)
            if _err:
                self._emit_recovery_process("recovery.resume_denied", {
                    "task_id": _resume_tid,
                    "session_id": str(context.get("_session_id") or ""),
                    "status": _status,
                    "reason": _reason[:200],
                })
                return {"error": _err,
                        "resume_status": _status,
                        "resumed_from": _resume_tid,
                        "resume_error": _reason[:300],
                        "agent": self.AGENT_ID}
            self._emit_recovery_process("recovery.resume_claim", {
                "task_id": _resume_tid,
                "session_id": str(context.get("_session_id") or ""),
                "channel": str(context.get("channel") or ""),
                "claim_enforced": False,
            })
            try:
                if _rec is None:
                    raise RuntimeError("recovery not attached")
                _owner = f"{self.AGENT_ID}:{uuid.uuid4().hex[:16]}"
                if _accepts_keyword(_rec.claim_resume, "subject"):
                    _result = _rec.claim_resume(_resume_tid, _owner,
                                                subject=_subject)
                else:
                    _result = _rec.claim_resume(_resume_tid, _owner)
                if not _result.acquired:
                    _reason = _result.reason or "claim rejected"
                    _resume_diag["claim_rejected"] = _reason
                    self._emit_recovery_process("recovery.resume_claim_rejected", {
                        "task_id": _resume_tid, "owner_id": _owner,
                        "reason": _reason})
                    return {"error": "resume_claim_rejected",
                            "resume_status": "claim_rejected",
                            "resumed_from": _resume_tid,
                            "resume_error": _reason[:300],
                            "agent": self.AGENT_ID}
                _claim = _result.claim
                if _claim is None:
                    raise RuntimeError("claim result missing claim")
                _claim_subject = str(getattr(_claim, "subject", "") or _subject)
                _claim_tok = _resume_claim.set({
                    "task_id": _claim.task_id, "owner_id": _claim.owner_id,
                    "lease_token": _claim.lease_token,
                    "subject": _claim_subject})
                self._emit_recovery_process("recovery.resume_claim_acquired", {
                    "task_id": _claim.task_id, "owner_id": _claim.owner_id,
                    "expires_at": _claim.expires_at})
            except Exception as e:
                _reason = f"{type(e).__name__}: {e}"[:200]
                _resume_diag["claim_failed"] = _reason
                self._emit_recovery_process("recovery.resume_claim_rejected", {
                    "task_id": _resume_tid, "reason": _reason})
                return {"error": "resume_claim_failed",
                        "resume_status": "claim_failed",
                        "resumed_from": _resume_tid,
                        "resume_error": _reason,
                        "agent": self.AGENT_ID}

        session_id = self._pinned_session(
            self.start_session(goal=task, entities=self._task_entities(task)), context)
        if str((context or {}).get("_session_id") or "").strip():
            self._session_id = session_id  # 槽位同步,use_skill 等读 self._session_id 的路径同会话
        _untrusted_set(self, bool(context.get("untrusted_source")))
        self._on_session_started(session_id, task, context)
        _hooks = getattr(self, "hooks", None)
        _inject_parts = []
        if _hooks is not None:
            _hr = _hooks.fire("agent_start", "", {
                "task": task, "agent_id": self.AGENT_ID,
                "sensitive": bool((context or {}).get("sensitive")
                                  or (context or {}).get("untrusted_source")),
                "unmasked_screenshot": bool((context or {}).get("unmasked_screenshot")),
                "secret_ref": str((context or {}).get("secret_ref") or ""),
            })
            if _hr.additional_context:
                _inject_parts.append(_hr.additional_context)
        _pref = self._prefs_context()
        if _pref:
            _inject_parts.append(_pref)
        _inject_tok = _reasoning_inject.set("\n\n".join(_inject_parts)) if _inject_parts else None
        _resume_cache = self._load_resume_cache(_resume_tid, diag=_resume_diag) if _resume_tid else {}
        _resume_tok = _resume_steps.set(_resume_cache) if _resume_cache else None

        def _resume_payload(hits: int) -> dict:
            status = _resume_status_of(bool(_resume_tid), _resume_cache, hits, _resume_diag)
            out = {"resume_status": status, "resumed_steps": int(hits)}
            if _resume_tid:
                out["resumed_from"] = _resume_tid
                out["resume_cache_entries"] = len(_resume_cache)
            if status == "failed":
                reasons = [_resume_diag[k] for k in _RESUME_FAILURE_KEYS
                           if _resume_diag.get(k)]
                out["resume_error"] = "; ".join(reasons)[:300]
            return out
        # 任务级结构化状态随任务创建/恢复。constraints 优先取显式参数,
        # 其次 context['_constraints'](HTTP 路径免改签名);恢复路径下约束/验收条件以已
        # 落盘快照为权威(_task_context_start),防「恢复时放宽约束」。
        _constraints = constraints if constraints is not None else context.get("_constraints")
        # 子目标的通道声明(创建时定,创建后不可放宽);恢复路径以快照为权威。
        _chan_plan = context.get("_channel_plan") if isinstance(
            context.get("_channel_plan"), dict) else None
        _tc = self._task_context_start(session_id, task, _constraints, _resume_tid,
                                       channel_plan=_chan_plan, diag=_resume_diag)
        _scope_val = _tc.resumed_from or _resume_tid or _tc.task_id
        _scope_tok = _task_scope.set(_scope_val)
        if _resume_tid and _resume_status_of(True, _resume_cache, 0, _resume_diag) == "failed":
            self._emit_recovery_process("recovery.resume_failed", {
                "task_id": _resume_tid,
                "session_id": session_id,
                "reason": "; ".join(_resume_diag[k] for k in _RESUME_FAILURE_KEYS
                                    if _resume_diag.get(k))[:300],
            })
        self._save_task_state(session_id, _tc)
        # 挂当前任务状态(contextvar 隔离,并发任务互不串写):
        # _settle 据此把已核验的文件产物落 artifacts,供终局结构检查
        _tc_tok = _active_tc.set(_tc)
        ctx = PipelineContext(agent=self, task=task, context=context,
                              session_id=session_id, stop_event=stop_event)
        # :本任务的调用状态收集器——contextvar 绑定,asyncio.to_thread 复制传播;
        # 归属是任务而非 Agent 实例,同一实例并发跑多任务时互不串扰。
        from ..core.call_status import (bind_collector, current_collector, reset_collector,
                                        settle_task_status)
        # 主管分派子 Agent 时子任务会绑定新收集器:记住父收集器,子任务的待确认桌面动作
        # 需要上交,否则只留在子任务返回体里,主管汇总后用户就看不到确认卡片了。
        _parent_col = current_collector()
        _col, _col_tok = bind_collector()

        def _stage_hook(name, _ctx):
            """stage 边界:续租并记 checkpoint,再转发给调用方的流式回调。"""
            if _claim_tok is not None:
                self._check_resume_claim("stage", heartbeat=True)
            self._record_stage(session_id, name)
            try:  # stage 边界同步一份 TaskContext 快照(fail-safe)
                _tc.set_focus(name)
                self._save_task_state(session_id, _tc)
            except Exception:
                pass
            if on_stage is not None:
                on_stage(name, _ctx)

        try:
            await self._cognitive_pipeline().run(ctx, on_stage=_stage_hook)
            _tool_trace = _col.tool_trace()
            if _tool_trace:
                ctx.extra["tool_trace"] = _tool_trace
            _verified = dict(ctx.verified or {})
            _evidence = _verified.pop("evidence", []) or []
            _keys = ("passed", "status", "tool_calls", "verified", "unverified",
                     "failed", "nodes", "warns", "max_delta", "last_delta")
            _verification = {k: _verified[k] for k in _keys if k in _verified}
            resp = {
                "result": ctx.result,
                "session_id": session_id,
                "agent": self.AGENT_ID,
                "thought_summary": self.thought_chain.get_summary(self.AGENT_ID),
                **(ctx.extra or {}),
                "verification": _verification,
                "evidence": _evidence,
            }
            _summary = resp.get("thought_summary")
            if isinstance(_summary, dict):
                try:
                    METRICS.record_agent_correctness(
                        self.AGENT_ID, _summary.get("block_rate", 0),
                        _summary.get("avg_confidence", 0))
                except Exception:
                    pass
            _plan = _plan_payload(ctx)
            if _plan:
                resp["plan"] = _plan
            resp.update(_resume_payload(_count_resumed_hits(_tool_trace)))
            if ctx.interrupted:
                resp["interrupted"] = True
            skill_status = (ctx.extra or {}).get("skill_status")
            skill_incomplete = bool(skill_status) and skill_status != "done"
            if skill_incomplete:
                resp["status"] = skill_status
                if skill_status == "needs_confirmation":
                    _r = ctx.result if isinstance(ctx.result, dict) else {}
                    resp["pending_action"] = {
                        "skill_id": (ctx.extra or {}).get("skill_id"),
                        "task": task,
                        "message": _r.get("message", ""),
                        # 把 nonce 带给调用方:critical 操作确认时必须原样回传
                        # (context['_confirm_nonce']),否则 confirmed=True 过不了 broker 校验。
                        "confirm_nonce": _r.get("confirm_nonce", ""),
                        "confirm_expires_at": _r.get("confirm_expires_at", 0.0),
                        # 前端只对 critical(send/pay/destructive)弹交互式审批卡
                        "critical": bool(_r.get("critical")),
                        "hint": "确认后带 context={'_confirmed': <skill_id>, '_confirm_nonce': '<确认码>'} "
                                "重跑本任务以执行(绑定到 skill_id 更安全;_confirmed=True 为概括确认)",
                    }
            # Agent 工具循环里发起、等待用户确认的桌面写操作(确认码不进模型上下文,只在这里交给调用方)。
            # 确认 = 直接执行这一条原样动作(POST /api/desktop/act + confirm_nonce),不重跑整个任务:
            # 重跑会让模型重新规划,参数一变确认码就对不上。
            _desk_pend = _col.pending_actions()
            if _desk_pend:
                if _parent_col is not None and _parent_col is not _col:
                    for _p in _desk_pend:
                        _parent_col.add_pending(_p)
                resp["pending_actions"] = _desk_pend
                if not skill_incomplete:
                    resp["status"] = "needs_confirmation"
                    resp["pending_action"] = _desk_pend[0]
                    skill_incomplete = True
            blocked = skill_incomplete or ctx.interrupted
            _emit_ctx = dict(context)
            _emit_ctx["_emit_verification"] = _verification
            _emit_ctx["_emit_evidence"] = _evidence
            self._emit_execution(task, ctx.result, blocked=blocked, context=_emit_ctx)
            self._maybe_store_preference(task)
            if _hooks is not None:
                _hooks.fire("agent_end", "", {"task": task, "agent_id": self.AGENT_ID,
                                              "result": resp.get("result"),
                                              "interrupted": bool(ctx.interrupted)})
            task_status = settle_task_status(
                _col, ctx.result,
                interrupted=bool(ctx.interrupted),
                blocked=bool(skill_incomplete))
            # 终局确定性核验:不依赖模型自我报告,只查执行期落账的
            # 产物证据。结构检查失败 → 拒绝成功终态(模型不能宣布没做成的任务完成)。
            from ..core import finish_gate as _fgate
            try:
                _gate = _fgate.evaluate(_tc)
            except Exception:
                _gate = None
            if _gate is not None and _tc is not None:
                try:
                    for ev in _fgate.events_from_report(_gate):
                        _tc.add_gate_event(**ev)
                except Exception:
                    pass
            def _append_gate_reason(message: str) -> None:
                r = resp.get("result")
                if isinstance(r, str):
                    resp["result"] = r + "\n" + message
                elif isinstance(r, dict):
                    sub = r.get("sub_result")
                    r["sub_result"] = (sub + "\n" + message) if isinstance(sub, str) else message
                else:
                    resp["result"] = message

            if _gate is not None:
                resp["finish_gate"] = _gate
                if _gate["status"] == _fgate.FAIL and task_status == "COMPLETED":
                    task_status = "FAILED"
                    _append_gate_reason(_fgate.reject_message(_gate))
                elif (_gate["status"] == _fgate.UNKNOWN
                      and task_status == "COMPLETED"
                      and resp.get("tool_trace")
                      and not resp.get("evidence")
                      and not resp.get("verification")):
                    task_status = "PARTIAL"
                    _append_gate_reason(_fgate.uncertain_message(_gate))
            resp["task_status"] = task_status
            try:  # 终态快照:状态随结算落盘,终态任务归档(不再参与自动续跑)
                _tc.set_status(task_status)
                if _gate is not None:
                    _tc.set_last_verified_state(f"finish_gate={_gate['status']}")
                resp["task_context"] = _tc.to_dict()
                self._save_task_state(session_id, _tc)
            except Exception:
                pass
            try:
                from ..core.task_semantics import SemanticLayer, semantic_layer_enabled
                if semantic_layer_enabled(context):
                    _hkc_client = None
                    _caps = getattr(self, "_caps", None)
                    if _caps is not None:
                        _hkc_handle = _caps.get("hkc")
                        if _hkc_handle is not None and getattr(_hkc_handle, "available", False):
                            _hkc_client = getattr(_hkc_handle, "client", None)
                    _memory_recall = None
                    _hmr = getattr(self, "hmr", None)
                    if _hmr is not None and callable(getattr(_hmr, "recall", None)):
                        _agent_id = self.AGENT_ID
                        _memory_recall = (lambda _q, top_k=2, _h=_hmr, _a=_agent_id:
                                          _h.recall(query=_q, agent_id=_a, top_k=top_k))
                    _contract = SemanticLayer(
                        hkc_client=_hkc_client, memory_recall=_memory_recall,
                    ).build(
                        _tc, entities=self._task_entities(task),
                        plan=_plan_payload(ctx), task_text=task,
                        verification=_verification or None, evidence=_evidence,
                    )
                    resp["task_contract"] = _contract.to_dict()
            except Exception:
                pass
            self._on_task_settled(session_id, task_status)
            if _resume_tid and _resume_tid != session_id:
                _rec = getattr(self, "_recovery", None)
                _fin = getattr(_rec, "task_finished", None)
                if callable(_fin):
                    try:
                        _fin(_resume_tid, status="resumed")
                    except Exception:
                        pass
            _release_outcome = "released"
            return resp
        except ResumeClaimLostError as e:
            _release_outcome = "expired"
            _resume_diag["claim_expired"] = e.reason
            self._emit_recovery_process("recovery.resume_claim_expired", {
                "task_id": e.task_id, "session_id": session_id,
                "reason": e.reason[:300]})
            try:
                _tc.set_status("FAILED")
                self._save_task_state(session_id, _tc)
            except Exception:
                pass
            self._on_task_settled(session_id, "FAILED")
            return {"error": "resume_claim_expired",
                    "resume_status": "claim_expired",
                    "session_id": session_id, "task_status": "FAILED",
                    "agent": self.AGENT_ID, **_resume_payload(0)}
        except HarnessBlockedError as e:
            _release_outcome = "failed"
            self._emit_execution(
                task, {"error": "harness_blocked", "reason": e.result.reason},
                blocked=True, context=context)
            if _hooks is not None:
                _hooks.fire("agent_end", "", {"task": task, "agent_id": self.AGENT_ID,
                                              "error": "harness_blocked"})
            try:  # 被拦截任务同样落终态快照(fail-safe)
                _tc.set_status("BLOCKED")
                self._save_task_state(session_id, _tc)
            except Exception:
                pass
            self._on_task_settled(session_id, "BLOCKED")
            return {"error": "harness_blocked", "reason": e.result.reason,
                    "session_id": session_id, "task_status": "BLOCKED",
                    **_resume_payload(0)}
        except Exception:
            _release_outcome = "failed"
            try:  # 异常路径落 FAILED 终态快照(fail-safe)
                _tc.set_status("FAILED")
                self._save_task_state(session_id, _tc)
            except Exception:
                pass
            self._on_task_settled(session_id, "FAILED")
            raise
        finally:
            if _claim is not None:
                try:
                    if _accepts_keyword(_rec.release_resume_claim, "subject"):
                        _released = _rec.release_resume_claim(
                            _claim.task_id, _claim.lease_token, _release_outcome,
                            subject=_claim_subject)
                    else:
                        _released = _rec.release_resume_claim(
                            _claim.task_id, _claim.lease_token, _release_outcome)
                    self._emit_recovery_process(
                        "recovery.resume_claim_released" if _released
                        else "recovery.resume_claim_expired", {
                            "task_id": _claim.task_id, "session_id": session_id,
                            "outcome": _release_outcome, "released": bool(_released)})
                except Exception as e:
                    self._emit_recovery_process("recovery.resume_claim_expired", {
                        "task_id": _claim.task_id, "session_id": session_id,
                        "outcome": _release_outcome,
                        "reason": f"{type(e).__name__}: {e}"[:200]})
            if _claim_tok is not None:
                _resume_claim.reset(_claim_tok)
            reset_collector(_col_tok)
            if _inject_tok is not None:
                _reasoning_inject.reset(_inject_tok)
            if _resume_tok is not None:
                _resume_steps.reset(_resume_tok)
            if _tc_tok is not None:
                _active_tc.reset(_tc_tok)
            if _scope_tok is not None:
                _task_scope.reset(_scope_tok)

    def run_task_stream(self, task: str, context: dict | None = None, stop_event=None):
        """流式任务执行(D1):**同步 generator**,逐 stage 吐进度 + act 逐 token 出字 + 最终结果。
        产出事件(dict,逐条给 SSE):
          {"stage": name}   每完成一个认知 stage(perceive→…→reflect)
          {"plan": {...}}   紧跟 plan stage:显式计划 {steps, flow, multi_step}(计划可见)
          {"delta": text}   act 的 LLM 逐 token(仅纯 LLM 路径;skill dispatch 路径无 token)
          {"result": {...}} 最终 run_task 返回体(含 interrupted/status/pending_action/plan 等)
          {"error": msg}    HarnessBlock 之外的异常(HarnessBlock 已被核心兜底进 result)

        与 `stream_reply` 同构(同步 generator,由 SSE 端点在后台线程迭代),复用共享的
        `_run_task_core`,故生命周期/返回体与非流式 `run_task` **完全一致**——只是多了逐 stage /
        逐 token 的即时反馈。`stop_event`(客户端断连)一处置位、两处生效:停管线 stage+
        停 act 的 LLM 生成(省 token)。opt-in:不走此方法的 `run_task` 路径完全不受影响。

        实现:worker 线程跑 `asyncio.run(_run_task_core(..., on_stage=…))`(与 /api/task 一样在
        工作线程内起独立事件循环),stage 回调 + token 回调把事件塞进线程安全 `queue.Queue`,
        本 generator 主体 drain 该队列并 yield。`_act_stream` contextvar 在 worker 内设置,随
        asyncio Task / to_thread 的上下文复制传播到 `_call_llm` → 触发 act 流式。"""
        import queue as _queue, threading as _threading, asyncio as _asyncio
        # 与 stream_reply 同一道输入闸门:任务路径不能被当作绕过口。
        _cg = getattr(self.router, "content_guard", None)
        if _cg is not None and _cg.enabled():
            _blocked = _cg.guard_input(str(task or ""))
            if _blocked.blocked:
                yield {"delta": _blocked.text}
                yield {"result": {"status": "blocked", "reply": _blocked.text,
                                  "reason": "content_guard"}}
                return
        bridge: "_queue.Queue" = _queue.Queue()
        _SENTINEL = object()

        def _on_stage(name, _ctx):
            bridge.put({"stage": name})
            if name == "plan":
                _plan = _plan_payload(_ctx)
                if _plan:
                    bridge.put({"plan": _plan})

        def _on_token(chunk):
            bridge.put({"delta": chunk})

        def _worker():
            token = _act_stream.set({"on_token": _on_token, "stop_event": stop_event})
            try:
                resp = _asyncio.run(self._run_task_core(
                    task, context, stop_event=stop_event, on_stage=_on_stage))
                if resp.get("evidence"):
                    bridge.put({"evidence": resp["evidence"]})
                bridge.put({"result": resp})
            except Exception as e:
                bridge.put({"error": str(e)})
            finally:
                _act_stream.reset(token)
                bridge.put(_SENTINEL)

        _ctx = contextvars.copy_context()
        _threading.Thread(target=_ctx.run, args=(_worker,),
                          daemon=True, name="task-stream").start()
        while True:
            item = bridge.get()
            if item is _SENTINEL:
                break
            yield item

    def _emit_execution(self, task, result, blocked: bool, context: dict):
        """把本 Agent 的任务执行发到事件脊柱 → TruthPipeline(共享真值记录)
 + CognitiveState/WS 可观测。修复"共享真值记录只在主管分发路径产生"的不一致:
 现在直连领域 Agent 的任务也统一走这条真值链。

 被主管分发/路由调用时(context['_no_emit']=True)跳过——由主管任务级别的统一
 `_emit_execution` 承载(后主管也走本模板),避免同一子任务双发。
 经能力中枢解析事件脊柱;无中枢(standalone/治理场景)则静默跳过。"""
        if context.get("_no_emit"):
            return
        caps = getattr(self, "_caps", None)
        spine = caps.get("event_spine") if caps is not None else None
        if spine is None:
            return
        try:
            _ver = context.get("_emit_verification")
            _evd = context.get("_emit_evidence")
            spine.publish("execution.completed", {
                "agent_id": self.AGENT_ID, "task": task,
                "result": result, "blocked": blocked,
                "verification": dict(_ver) if isinstance(_ver, dict) else {},
                "evidence": list(_evd)[:5] if isinstance(_evd, list) else []},
                source=self.AGENT_ID)
        except Exception:
            pass

    async def _execute(self, task: str, context: dict, session_id: str,
                       memories: list) -> tuple:
        """领域执行步骤(召回之后 → 返回之前)。返回 (result, extra_dict)。
        领域 Agent 必须实现。SupervisorAgent 例外:它的 pipeline 不含 act stage
        (路由分发由 supervisor_stages 的 dispatch stage 承担),不会走到本钩子。"""
        raise NotImplementedError(f"{self.AGENT_ID} 未实现 _execute()")

    def situation(self) -> dict:
        """本 Agent 的领域态势:声明自己的 domain + 状态 + 告警。默认无领域态势。
        领域 Agent 覆盖。编排层据此**通用聚合**,不需懂任何领域内部 API。
        返回 {} 或 {"domain": str, "status": dict, "alerts": [ {domain,severity,msg} ]}。"""
        return {}

    def concede(self, req, verdict: str):
        """【协商闭环】本 Agent 作为**发起方**被拒后,能否让步?

        返回修订后的 payload(dict)→ 编排层拿去再裁决一轮;返回 None → 让无可让,认输。
        默认 None:**不让步**,行为与协商前逐字一致 —— 所以给所有未实现本钩子的 Agent
        接上协商协议是零风险的(只有实现了 concede 的领域 Agent 才会真的多跑回合)。

        让步逻辑必须留在**发起方领域**(编排层不懂"改高铁/换酒店"是什么意思)。
        """
        return None

    def handle_cross_request(self, req) -> None:
        """处理跨 Agent 请求,用**本领域守门人**裁决(就地写 req.status / req.verdict)。
        默认:无特殊审批,放行。领域 Agent 覆盖。req 为鸭子类型(读 request_type/payload,
        写 status/verdict),故不与 orchestration 形成 import 依赖。"""
        req.status = "approved"
        req.verdict = "无需特殊审批"


    def get_status(self) -> dict:
        return {
            "agent_id": self.AGENT_ID,
            "agent_name": self.AGENT_NAME,
            "session_id": self._session_id,
            "harness": {
                "shadow_mode": self.harness.is_shadow_mode,
                "thresholds": self.harness.thresholds,
                "policy": self.harness.get_policy_summary(),
            },
            "thought_chain": self.thought_chain.get_summary(self.AGENT_ID),
        }
