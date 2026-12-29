"""步级端云协同决策内核。端侧保留升级判定权，云侧只提供执行增强或建议。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import deque
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from types import SimpleNamespace

POLICIES = ("conservative", "balanced", "performance")
DEGRADE_REASONS = ("unavailable", "offline", "quota", "rate_limited", "budget_exhausted")
BEFORE_TOOL_CALL = "before_tool_call"
AFTER_TOOL_CALL = "after_tool_call"
_MAX_ESCALATE_BYTES = 64 * 1024
_NEUTRAL_SKILL = SimpleNamespace(secret_ref="", requires_audit=False)

current_decision_id: ContextVar[str] = ContextVar("edge_cloud_decision_id", default="")


@dataclass(frozen=True)
class StepContext:
    step_id: str = ""
    session_id: str = ""
    agent_id: str = ""
    skill_id: str = ""
    node_type: str = ""
    conf: float = 1.0
    harness_status: str = "PASS"
    bytes_out: int = 0
    retry_count: int = 0
    step_budget: int = 3
    interactive: bool = False


@dataclass(frozen=True)
class StepDecision:
    action: str
    backend: str
    model_tier: str
    reason: str = ""
    degraded: bool = False
    decision_id: str = ""
    policy: str = "conservative"
    degrade_mode: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class CloudCapability:
    available: bool
    reason: str = ""
    serve_health: str = ""
    executor_mode: str = ""
    providers: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        d = asdict(self)
        d["providers"] = list(self.providers)
        return d


class EdgeCloudAudit:
    def __init__(self, path: str | None = None, max_records: int = 1000):
        self.path = (path if path is not None
                     else os.environ.get("FOXCLAW_EDGE_CLOUD_AUDIT_PATH", ""))
        self.max_records = max(1, int(max_records))
        self._records: deque[dict] = deque(maxlen=self.max_records)
        self._lock = threading.Lock()

    def record(self, decision: StepDecision, ctx: StepContext | None = None) -> dict:
        row = {
            "ts": time.time(), "decision_id": decision.decision_id,
            "step_id": str(getattr(ctx, "step_id", "") or ""),
            "backend": decision.backend, "action_type": decision.action,
            "model_tier": decision.model_tier, "policy": decision.policy,
            "reason": decision.reason, "degraded": bool(decision.degraded),
            "degrade_mode": getattr(decision, "degrade_mode", ""),
            "bytes_out": int(getattr(ctx, "bytes_out", 0) or 0),
        }
        with self._lock:
            self._records.append(row)
            self._append(row)
        return row

    def recent(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = list(self._records)
        return rows[-max(1, int(limit)):][::-1]

    def stats(self) -> dict:
        with self._lock:
            rows = list(self._records)
        total = len(rows)
        cloud = sum(1 for r in rows if r["backend"] == "serve")
        return {
            "total": total, "cloud_steps": cloud,
            "cloud_ratio": round(cloud / total, 4) if total else 0.0,
            "degraded": sum(1 for r in rows if r["degraded"]),
            "bytes_out_total": sum(int(r["bytes_out"]) for r in rows),
        }

    def _append(self, row: dict):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass


class CloudCapabilityView:
    def __init__(self, *, executor=None, model_router=None, offline=False,
                 quota_exhausted=False, rate_limited=False, budget_exhausted=False):
        self.executor = executor
        self.model_router = model_router
        self.offline = bool(offline)
        self.quota_exhausted = bool(quota_exhausted)
        self.rate_limited = bool(rate_limited)
        self.budget_exhausted = bool(budget_exhausted)

    def snapshot(self) -> CloudCapability:
        svc = getattr(self.executor, "svc", None)
        health = getattr(svc, "health", None) or {}
        status = str(health.get("status") or "")
        if self.offline:
            reason = "offline"
        elif self.quota_exhausted:
            reason = "quota"
        elif self.rate_limited:
            reason = "rate_limited"
        elif self.budget_exhausted:
            reason = "budget_exhausted"
        elif status and status != "ok":
            reason = "unavailable"
        else:
            reason = ""
        provider = str(getattr(self.model_router, "provider", "") or "")
        providers = (provider,) if provider and provider != "stub" else ()
        return CloudCapability(
            available=not reason, reason=reason, serve_health=status,
            executor_mode=str(getattr(self.executor, "executor_mode", "") or ""),
            providers=providers)


def degrade_action(reason: str, *, safety_critical: bool = False) -> str:
    if not reason:
        return "normal"
    if safety_critical:
        return "blocked"
    return {
        "unavailable": "local_fallback",
        "offline": "local_only",
        "quota": "defer",
        "rate_limited": "defer",
        "budget_exhausted": "fast_only",
    }.get(reason, "local_only")


class EdgeCloudRouter:
    def __init__(self, executor=None, *, policy=None, step_budget=None,
                 cloud_ratio_max=None, model_tier_fn=None, capability_view=None,
                 audit=None):
        self.executor = executor
        chosen = (policy if policy is not None
                  else os.environ.get("FOXCLAW_EDGE_CLOUD_POLICY", "conservative")).strip().lower()
        if chosen not in POLICIES:
            raise ValueError(f"FOXCLAW_EDGE_CLOUD_POLICY 只能是 {', '.join(POLICIES)}")
        self.policy = chosen
        raw_budget = (step_budget if step_budget is not None
                      else os.environ.get("FOXCLAW_EDGE_CLOUD_STEP_BUDGET", "3"))
        self.step_budget = max(1, int(raw_budget))
        raw_ratio = (cloud_ratio_max if cloud_ratio_max is not None
                     else os.environ.get("FOXCLAW_EDGE_CLOUD_CLOUD_RATIO_MAX", "0.5"))
        self.cloud_ratio_max = min(1.0, max(0.0, float(raw_ratio)))
        self.model_tier_fn = model_tier_fn
        self.capability_view = capability_view
        self.audit = audit
        self._local = threading.local()
        self._total = 0
        self._cloud = 0
        self.recent: deque[StepDecision] = deque(maxlen=200)

    def _ratio_ok(self) -> bool:
        return self._total == 0 or (self._cloud / self._total) < self.cloud_ratio_max

    def _emit(self, decision: StepDecision) -> StepDecision:
        self._total += 1
        if decision.backend == "serve":
            self._cloud += 1
        self.recent.append(decision)
        return decision

    def _blocking(self, did: str, reason: str) -> StepDecision:
        return StepDecision(
            action="blocked", backend="blocked", model_tier="fast",
            reason=reason, decision_id=did, policy=self.policy)

    def _tier(self, ctx: StepContext, action: str) -> str:
        if self.model_tier_fn is not None:
            return str(self.model_tier_fn(ctx))
        return "smart" if action in ("serve_act", "escalate", "advisory") else "fast"

    def _degrade(self, d: StepDecision, cap: CloudCapability | None,
                 critical: bool) -> StepDecision:
        if cap is None or cap.available or d.action == "blocked":
            return d
        action = degrade_action(cap.reason, safety_critical=critical)
        tail = f" | degraded:{cap.reason}/{action}"
        if action == "blocked":
            return StepDecision("blocked", "blocked", "fast", d.reason + tail,
                                True, d.decision_id, self.policy)
        if action in ("local_only", "local_fallback", "defer", "fast_only"):
            return StepDecision("local_act", "local", "fast", d.reason + tail,
                                True, d.decision_id, self.policy, degrade_mode=action)
        return d

    def route(self, ctx: StepContext, skill=None) -> StepDecision:
        from types import SimpleNamespace
        did = uuid.uuid4().hex[:16]
        cap = self.capability_view.snapshot() if self.capability_view is not None else None
        if isinstance(skill, dict):
            skill = SimpleNamespace(**skill)

        def _sf(name: str, default=""):
            if isinstance(skill, dict):
                return skill.get(name, default)
            return getattr(skill, name, default)

        critical = bool(_sf("secret_ref", "") or _sf("requires_audit", False))
        if _sf("secret_ref", ""):
            decision = self._blocking(did, "secret_ref 绑定技能禁止交云端")
        elif self.executor is None:
            if critical:
                decision = self._blocking(did, "requires_audit 无执行器不可证明云端治理，fail-closed")
            else:
                decision = StepDecision("local_act", "local", "fast",
                                        "no executor", False, did, self.policy)
        else:
            base = self.executor.route(skill if skill is not None else _NEUTRAL_SKILL)
            backend = base.backend
            reason = getattr(base, "message", "")
            degraded = bool(getattr(base, "degraded", False))
            if backend == "blocked":
                decision = self._blocking(did, reason or "executor blocked")
            elif self.policy == "conservative":
                action = "serve_act" if backend == "serve" else "local_act"
                decision = StepDecision(
                    action=action, backend=backend, model_tier=self._tier(ctx, action),
                    reason=reason or "conservative", degraded=degraded,
                    decision_id=did, policy=self.policy)
            else:
                conf_limit = 0.6 if self.policy == "balanced" else 0.75
                retry_threshold = 2 if self.policy == "balanced" else 1
                bad_harness = ctx.harness_status in ("WARN", "BLOCK", "REGRESSION", "PENDING")
                need_advice = (ctx.conf < conf_limit or bad_harness
                               or ctx.retry_count >= retry_threshold)
                escalate = (backend != "local"
                            and (ctx.retry_count >= retry_threshold or ctx.conf < conf_limit)
                            and ctx.step_budget > 0
                            and ctx.bytes_out <= _MAX_ESCALATE_BYTES
                            and self._ratio_ok())
                if escalate:
                    action, final_backend, why = "escalate", "serve", "step escalation"
                elif need_advice:
                    action, final_backend, why = "advisory", backend, "advisory requested"
                elif backend == "serve":
                    action, final_backend, why = "serve_act", "serve", reason or "executor serve"
                else:
                    action, final_backend, why = "local_act", "local", reason or "local default"
                decision = StepDecision(
                    action=action, backend=final_backend, model_tier=self._tier(ctx, action),
                    reason=why, degraded=degraded, decision_id=did, policy=self.policy)
        decision = self._degrade(decision, cap, critical)
        self._emit(decision)
        if self.audit is not None:
            self.audit.record(decision, ctx)
        return decision

    def attach(self, hooks, *, thought_chain=None):
        current_decision_id.set("")

        def _on_before_tool_call(ctx):
            step = StepContext(
                step_id=str(ctx.get("step_id") or ""),
                session_id=str(ctx.get("session_id") or ""),
                agent_id=str(ctx.get("agent_id") or ""),
                skill_id=str(ctx.get("skill_id") or ""),
                conf=float(ctx.get("conf", 1.0) or 1.0),
                harness_status=str(ctx.get("harness_status") or "PASS"),
                bytes_out=int(ctx.get("bytes_out") or 0),
                retry_count=int(ctx.get("retry_count") or 0),
            )
            decision = self.route(step, ctx.get("skill"))
            old = getattr(self._local, "token", None)
            if old is not None:
                current_decision_id.reset(old)
            self._local.token = current_decision_id.set(decision.decision_id)
            if thought_chain is not None and ctx.get("node_id"):
                thought_chain.update_metadata(
                    str(ctx["node_id"]), {"edge_cloud": decision.to_dict()})
            if decision.action == "blocked":
                if thought_chain is not None and ctx.get("node_id"):
                    thought_chain.update_metadata(
                        str(ctx["node_id"]), {"edge_cloud": decision.to_dict()})
                token = getattr(self._local, "token", None)
                if token is not None:
                    current_decision_id.reset(token)
                    self._local.token = None
                return {"block": True, "reason": decision.reason or "端云路由阻断"}
            return {}

        def _on_after_tool_call(_ctx):
            token = getattr(self._local, "token", None)
            if token is not None:
                current_decision_id.reset(token)
                self._local.token = None

        hooks.register(BEFORE_TOOL_CALL, _on_before_tool_call, name="edge_cloud_step_router")
        for event in (AFTER_TOOL_CALL, "on_error", "on_loop"):
            hooks.register(event, _on_after_tool_call, name="edge_cloud_clear_decision")
        return _on_before_tool_call
