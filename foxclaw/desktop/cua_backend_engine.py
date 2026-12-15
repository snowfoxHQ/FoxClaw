"""后端驱动引擎：实现与 CuaEngine 相同的 active/propose 接口，内部走可插拔后端注册表。

- active()：注册表非空即可用（无门控探针的后端草案路径）。
- propose()：route_backend 风险分级 → 选后端 → decide（闭源后端内部已遮罩）→
  归一化动作 → 写 cua_api_call 审计 → 返回 CuaProposal（下游两阶段确认不变）。
"""
from __future__ import annotations

from .cua import CuaProposal
from .cua_backends import BackendRegistry, route_backend
from .cua_evidence import record_cua_call


class BackendEngine:
    def __init__(self, registry: BackendRegistry, *, auditor=None,
                 strongest_name: str = "", default_name: str = "local"):
        self.registry = registry
        self._auditor = auditor
        self._strongest = strongest_name
        self._default = default_name
        self.last_route = None
        self.last_backend = None

    def active(self, force: bool = False) -> bool:
        return bool(self.registry.names())

    def propose(self, frame_b64: str, task_goal: str,
                history: list | None = None, risk_hint: str = "") -> CuaProposal:
        goal = f"{risk_hint} {task_goal}".strip()
        route = route_backend(goal, self.registry.names(), default=self._default,
                              strongest_name=self._strongest)
        self.last_route = route
        if not route.backend_name:
            return CuaProposal(approved=False, reason=route.reason, source="router")
        backend = self.registry.get(route.backend_name)
        if backend is None:
            return CuaProposal(approved=False, reason="后端不可解析", source="router")
        self.last_backend = backend

        actions = backend.decide(frame_b64, goal, history)
        if not actions:
            return CuaProposal(approved=False, reason="后端无候选动作（可能未 opt-in 外发）",
                               source=backend.meta.name)
        record_cua_call(self._auditor, backend.meta, frame_b64,
                        response=str([a.type for a in actions]))
        return CuaProposal(
            actions=[(a.type, a.args) for a in actions],
            approved=True,
            reason=(f"{route.reason}; backend={backend.meta.name}; "
                    f"force_hitl={route.force_hitl}"),
            source=backend.meta.name,
        )
