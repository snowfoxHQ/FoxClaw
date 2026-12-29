"""Foxclaw 内置 MCP 服务器:把只读知识(HKC)+记忆(HMR)暴露成 MCP 工具,
让任何 MCP 客户端(Claude Desktop/Cursor/别的 Agent)能调用个人知识与记忆。
默认关(FOXCLAW_MCP_SERVER=1 开),挂 /api/mcp/,受 X-API-Key 鉴权。
安全:knowledge_*/memory_recall 只读;ask_foxclaw(需再开 FOXCLAW_MCP_AGENTS)会驱动 Agent
     并写入记忆/审计,非只读。工具名/描述中性,错误对外脱敏(不泄露内部细节/架构)。"""
from __future__ import annotations
import os
import time
import threading
from mcp.server.fastmcp import FastMCP

_MAX_TOP_K = 50
_MAX_QUERY = 2000


class _RateLimiter:
    """令牌桶限流(线程安全)。防外部刷爆:读工具与 ask_foxclaw 各一桶。"""
    def __init__(self, per_min: int):
        self.capacity = max(1, int(per_min))
        self.tokens = float(self.capacity)
        self.rate = self.capacity / 60.0
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _clamp_top_k(v, default: int = 5) -> int:
    try:
        return max(1, min(int(v), _MAX_TOP_K))
    except Exception:
        return default


def _clean_query(q) -> str:
    return (str(q or "")[:_MAX_QUERY])


def _external_action(sid: str):
    """给「非技能动作」(如外部驱动 Agent)做个最小 skill 替身,好走同一套权限门。

    鸭子类型,只提供 permission.evaluate 真正读的字段;不 import skills 包(避免启停期的
    包级循环)。side_effect=write + external=True 是事实描述:它确实有副作用且面向外部。
    """
    from types import SimpleNamespace
    return SimpleNamespace(id=sid, kind="mcp", params={"task": {"required": True}},
                           side_effect="write", external=True,
                           destructive=False, read_only=False)


def _policy_error(gate, rules, task: str) -> str | None:
    """外部驱动动作的准入裁决。返回 None = 放行,否则返回错误码。

    为什么这里要单独判:外部客户端「绕开工具直接驱动 Agent」,若不过门,宿主配的
    deny(封杀某动作)和 ask(要求人工)对它完全无效。
    MCP 没有交互确认通道 → 命中 ask 规则即拒,而不是放行后等一个永远不会来的确认;
    其余常规 ask(副作用 / external)由 FOXCLAW_MCP_AGENTS=1 这道显式开关承担授权。
    """
    if gate is None:
        return None
    from foxclaw.skills.permission import ASK_RULE, MISSING_PARAMS
    v = gate.check_action(_external_action("mcp:ask_foxclaw"), {"task": task},
                          rules=rules, mode="strict", confirmed=False)
    code = getattr(v.raw, "reason_code", "") or ""
    if getattr(v, "level", "") == "deny":
        return "blocked"
    if code == ASK_RULE:
        return "needs_confirmation"
    if code == MISSING_PARAMS:
        return "missing arguments"
    return None


def build_foxclaw_mcp(os_getter, expose_agents: bool = False) -> FastMCP:
    """os_getter:无参回调,返回当前 Foxclaw 实例(惰性,启动后才有)。
    expose_agents:另开一道开关才暴露 Agent 调度(有副作用面,默认关)。"""
    mcp = FastMCP("Foxclaw Knowledge", stateless_http=True, streamable_http_path="/")
    read_limiter = _RateLimiter(_env_int("FOXCLAW_MCP_RATE_READ", 120))
    agent_limiter = _RateLimiter(_env_int("FOXCLAW_MCP_RATE_AGENT", 20))

    @mcp.tool()
    def knowledge_search(query: str, top_k: int = 5, domain: str = "") -> list:
        """在个人知识库中检索相关知识条目(只读)。返回每条的 id/名称/摘要/类型。"""
        if not read_limiter.allow():
            return [{"error": "rate limited"}]
        try:
            hkc = getattr(os_getter(), "hkc", None)
            if hkc is None or not getattr(hkc, "available", False):
                return []
            hits = hkc.client.search(_clean_query(query), mode="hybrid",
                                     top_k=_clamp_top_k(top_k), domain=str(domain or "")[:120])
            return [{"id": getattr(h, "ku_id", "") or getattr(h, "id", ""),
                     "name": getattr(h, "name", ""),
                     "summary": getattr(h, "summary", ""),
                     "type": str(getattr(h, "ku_type", "")),
                     "claim_status": getattr(h, "claim_status", "") or "",
                     "epistemic_confidence": getattr(h, "epistemic_confidence", None),
                     "relevance_score": getattr(h, "score", None),
                     "source_text": getattr(h, "source_text", "") or "",
                     "sources": list(getattr(h, "sources", []) or []),
                     "supports": list(getattr(h, "supports", []) or []),
                     "contradicts": list(getattr(h, "contradicts", []) or []),
                     "conflict_refs": list(getattr(h, "conflict_refs", []) or []),
                     "evidence": list(getattr(h, "evidence", []) or []),
                     "source_location": dict(getattr(h, "source_location", {}) or {})}
                    for h in (hits or [])]
        except Exception:
            return [{"error": "internal error"}]

    @mcp.tool()
    def knowledge_get(ku_id: str) -> dict:
        """按 id 取一个知识条目的详情(只读)。"""
        if not read_limiter.allow():
            return {"error": "rate limited"}
        try:
            hkc = getattr(os_getter(), "hkc", None)
            if hkc is None or not getattr(hkc, "available", False):
                return {"error": "knowledge base unavailable"}
            ku = hkc.container.graph_store.get(str(ku_id or "")[:200])
            if ku is None:
                return {"error": "not_found"}
            extra = getattr(ku, "extra", None) or {}
            ku_type = str(getattr(getattr(ku, "ku_type", None), "value", "") or getattr(ku, "ku_type", ""))
            cs_raw = getattr(ku, "claim_status", None)
            claim_status = str(getattr(cs_raw, "value", cs_raw) or extra.get("claim_status", "") or "")
            if ku_type == "Claim" and not claim_status:
                claim_status = "pending"
            sources = list(getattr(ku, "sources", []) or [])
            supports = list(getattr(ku, "supports", []) or [])
            contradicts = list(getattr(ku, "contradicts", []) or [])
            ev_ids = []
            for eid in supports + sources:
                if eid and eid not in ev_ids:
                    ev_ids.append(eid)
            evidence = []
            for eid in ev_ids[:5]:
                ev = hkc.container.graph_store.get(eid)
                if ev is None:
                    continue
                st = getattr(ev, "source_type", "")
                evidence.append({
                    "ku_id": ev.ku_id, "name": getattr(ev, "name", ""),
                    "source": getattr(ev, "source", ""),
                    "source_type": getattr(st, "value", str(st or "")),
                    "summary": getattr(ev, "summary", ""),
                })
            return {"id": getattr(ku, "ku_id", ku_id), "name": getattr(ku, "name", ""),
                    "summary": getattr(ku, "summary", ""), "type": ku_type,
                    "claim_status": claim_status,
                    "epistemic_confidence": (getattr(ku, "confidence", None)
                                             if ku_type == "Claim" else None),
                    "relevance_score": None,
                    "source_text": (getattr(ku, "source_text", "")
                                    or extra.get("source_text", "") or ""),
                    "source_location": dict(extra.get("source_location") or {}),
                    "sources": sources, "supports": supports,
                    "contradicts": contradicts,
                    "conflict_refs": list(getattr(ku, "conflict_refs", []) or []),
                    "evidence": evidence,
                    "domain": getattr(ku, "domain", ""),
                    "tags": list(getattr(ku, "tags", []) or [])}
        except Exception:
            return {"error": "internal error"}

    @mcp.tool()
    def memory_recall(query: str, top_k: int = 5) -> list:
        """在个人记忆中召回相关内容(只读;仅助手层+共享层)。"""
        if not read_limiter.allow():
            return [{"error": "rate limited"}]
        try:
            hmr = getattr(os_getter(), "hmr", None)
            if hmr is None:
                return []
            res = hmr.recall(query=_clean_query(query), agent_id="supervisor", top_k=_clamp_top_k(top_k))
            return [{"id": r.get("id", ""), "content": r.get("content", ""),
                     "type": r.get("type", "")} for r in (res or [])]
        except Exception:
            return [{"error": "internal error"}]

    @mcp.tool()
    def edge_cloud_plan(conf: float = 1.0, agent_id: str = "",
                        harness_status: str = "PASS", bytes_out: int = 0,
                        retry_count: int = 0) -> dict:
        """只读预演一次执行位置决策，不执行任务、不写状态。"""
        if not read_limiter.allow():
            return {"error": "rate limited"}
        try:
            from .core.edge_cloud import EdgeCloudRouter, StepContext
            os_ = os_getter()
            current = getattr(os_, "edge_cloud_router", None) if os_ is not None else None
            if current is None:
                current = EdgeCloudRouter()
            probe = EdgeCloudRouter(
                current.executor, policy=current.policy,
                step_budget=current.step_budget,
                cloud_ratio_max=current.cloud_ratio_max,
                capability_view=current.capability_view)
            return probe.route(StepContext(
                agent_id=str(agent_id or "")[:40],
                conf=max(0.0, min(1.0, float(conf))),
                harness_status=str(harness_status or "PASS")[:32],
                bytes_out=max(0, int(bytes_out)),
                retry_count=max(0, int(retry_count)))).to_dict()
        except Exception:
            return {"error": "internal error"}

    if expose_agents:
        @mcp.tool()
        async def ask_foxclaw(task: str, agent: str = "supervisor") -> dict:
            """把一个任务交给 Foxclaw 的认知 Agent 处理(主管默认自动分诊到财务/行政/办公/助手)。
            返回 {reply, dispatched_to}。
            ⚠ 非只读:执行过程会写入个人记忆(HMR)与审计链。有副作用的**技能**调用(写/发送/支付)
            会被内部权限门拦下需确认,MCP 无法确认→不执行;但记忆写入等内部副作用仍会发生。
            因此这是"写能力"工具,仅在 FOXCLAW_MCP_AGENTS=1 且鉴权下暴露。"""
            if not agent_limiter.allow():
                return {"error": "rate limited"}
            import asyncio as _a
            os_ = os_getter()
            if os_ is None:
                return {"error": "not ready"}
            task = _clean_query(task)
            agent = str(agent or "supervisor")[:40]
            if not task.strip():
                return {"error": "missing arguments"}
            err = _policy_error(getattr(os_, "policy_gate", None),
                                getattr(getattr(os_, "skill_adapter", None), "rules", None),
                                task)
            if err:
                return {"error": err}

            def _work():
                from foxclaw.agents.base import _suppress_memory
                _suppress_memory.set(True)
                return os_.scheduler.run(
                    lambda: _a.run(os_.run(task, agent)),
                    agent_id=agent, task=task)
            try:
                res = await _a.to_thread(_work)
            except Exception:
                return {"error": "internal error"}
            if not isinstance(res, dict):
                return {"reply": str(res), "dispatched_to": agent}
            _inner = res
            for _ in range(4):
                if not isinstance(_inner, dict):
                    break
                _nxt = _inner.get("sub_result")
                if _nxt is None:
                    _nxt = _inner.get("result")
                if isinstance(_nxt, dict):
                    _inner = _nxt
                    continue
                if isinstance(_nxt, str) and _nxt.strip():
                    return {"reply": _nxt,
                            "dispatched_to": _inner.get("dispatched_to") or agent}
                break
            if isinstance(_inner, dict):
                reply = (_inner.get("summary") or _inner.get("reply")
                         or _inner.get("error") or _inner.get("result") or "")
                dispatched = _inner.get("dispatched_to") or res.get("agent") or agent
            else:
                reply = str(_inner or "")
                dispatched = res.get("agent") or agent
            return {"reply": str(reply), "dispatched_to": dispatched}

    return mcp
