"""步级端云协同决策内核。端侧保留升级判定权，云侧只提供执行增强或建议。"""
from __future__ import annotations

import os
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from types import SimpleNamespace

POLICIES = ("conservative", "balanced", "performance")
BEFORE_TOOL_CALL = "before_tool_call"
_MAX_ESCALATE_BYTES = 64 * 1024
_NEUTRAL_SKILL = SimpleNamespace(secret_ref="", requires_audit=False)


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

    def to_dict(self) -> dict:
        return asdict(self)


class EdgeCloudRouter:
    def __init__(self, executor=None, *, policy=None, step_budget=None,
                 cloud_ratio_max=None, model_tier_fn=None):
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

    def _blocked(self, did: str, reason: str) -> StepDecision:
        return self._emit(StepDecision(
            action="blocked", backend="blocked", model_tier="fast",
            reason=reason, decision_id=did, policy=self.policy))

    def _tier(self, ctx: StepContext, action: str) -> str:
        if self.model_tier_fn is not None:
            return str(self.model_tier_fn(ctx))
        return "smart" if action in ("serve_act", "escalate", "advisory") else "fast"

    def route(self, ctx: StepContext, skill=None) -> StepDecision:
        did = uuid.uuid4().hex[:16]
        if getattr(skill, "secret_ref", ""):
            return self._blocked(did, "secret_ref 绑定技能禁止交云端")
        audit = bool(getattr(skill, "requires_audit", False))
        if self.executor is None:
            if audit:
                return self._blocked(did, "requires_audit 无执行器不可证明云端治理，fail-closed")
            backend, reason, degraded = "local", "no executor", False
        else:
            base = self.executor.route(skill if skill is not None else _NEUTRAL_SKILL)
            backend = base.backend
            reason = getattr(base, "message", "")
            degraded = bool(getattr(base, "degraded", False))
            if backend == "blocked":
                return self._blocked(did, reason or "executor blocked")

        if self.policy == "conservative":
            action = "serve_act" if backend == "serve" else "local_act"
            return self._emit(StepDecision(
                action=action, backend=backend, model_tier=self._tier(ctx, action),
                reason=reason or "conservative", degraded=degraded,
                decision_id=did, policy=self.policy))

        conf_limit = 0.6 if self.policy == "balanced" else 0.75
        retry_threshold = 2 if self.policy == "balanced" else 1
        bad_harness = ctx.harness_status in ("WARN", "BLOCK", "REGRESSION", "PENDING")
        need_advice = ctx.conf < conf_limit or bad_harness or ctx.retry_count >= retry_threshold
        escalate = (backend != "local"
                    and (ctx.retry_count >= retry_threshold or ctx.conf < conf_limit)
                    and ctx.step_budget > 0
                    and ctx.bytes_out <= _MAX_ESCALATE_BYTES
                    and self._ratio_ok())

        if escalate:
            action, final_backend = "escalate", "serve"
            why = "step escalation"
        elif need_advice:
            action, final_backend = "advisory", backend
            why = "advisory requested"
        elif backend == "serve":
            action, final_backend = "serve_act", "serve"
            why = reason or "executor serve"
        else:
            action, final_backend = "local_act", "local"
            why = reason or "local default"
        return self._emit(StepDecision(
            action=action, backend=final_backend, model_tier=self._tier(ctx, action),
            reason=why, degraded=degraded, decision_id=did, policy=self.policy))

    def attach(self, hooks, *, thought_chain=None):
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
            if thought_chain is not None and ctx.get("node_id"):
                thought_chain.update_metadata(
                    str(ctx["node_id"]), {"edge_cloud": decision.to_dict()})
            return {}

        hooks.register(BEFORE_TOOL_CALL, _on_before_tool_call, name="edge_cloud_step_router")
        return _on_before_tool_call
