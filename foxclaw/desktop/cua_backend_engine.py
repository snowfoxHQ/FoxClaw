"""后端驱动引擎：实现与 CuaEngine 相同的 active/propose 接口，内部走可插拔后端注册表。

- active()：注册表非空，且注入的门控/可用性探针（如有）通过；探针异常 fail-closed。
- propose()：route_backend 风险分级 → 选后端 → decide（闭源后端内部已遮罩）→
  归一化动作 → 写 cua_api_call 审计 → 返回 CuaProposal（下游两阶段确认不变）。
"""
from __future__ import annotations

import time

from .cua import CuaProposal
from .cua_backends import BackendRegistry, route_backend
from .cua_evidence import record_cua_call


class BackendEngine:
    def __init__(self, registry: BackendRegistry, *, auditor=None,
                 strongest_name: str = "", default_name: str = "local",
                 gate_probe=None, probe_ttl: float = 30.0):
        self.registry = registry
        self._auditor = auditor
        self._strongest = strongest_name
        self._default = default_name
        self._gate_probe = gate_probe
        self._probe_ttl = float(probe_ttl) if float(probe_ttl) > 0 else 30.0
        self._last_probe = 0.0
        self._probe_ok = False
        self.last_route = None
        self.last_backend = None

    def active(self, force: bool = False) -> bool:
        if not self.registry.names():
            return False
        if self._gate_probe is None:
            return True
        now = time.time()
        if not force and (now - self._last_probe) < self._probe_ttl:
            return self._probe_ok
        try:
            ok = bool(self._gate_probe())
        except Exception:
            ok = False
        self._probe_ok, self._last_probe = ok, now
        return ok

    def propose(self, frame_b64: str, task_goal: str,
                history: list | None = None, risk_hint: str = "",
                backend: str = "") -> CuaProposal:
        goal = f"{risk_hint} {task_goal}".strip()
        route = route_backend(goal, self.registry.names(), default=self._default,
                              strongest_name=self._strongest)
        self.last_route = route
        selected = route.backend_name
        explicit = str(backend or "").strip()
        if explicit:
            if explicit not in self.registry.names():
                return CuaProposal(approved=False,
                                   reason=f"显式后端未注册或未允许: {explicit}",
                                   source="router")
            if route.force_hitl and (not selected or explicit != selected):
                return CuaProposal(approved=False,
                                   reason="高危任务不允许切换到非路由后端",
                                   source="router")
            selected = explicit
        if not selected:
            return CuaProposal(approved=False, reason=route.reason, source="router")
        backend_obj = self.registry.get(selected)
        if backend_obj is None:
            return CuaProposal(approved=False, reason="后端不可解析", source="router")
        self.last_backend = backend_obj

        actions = backend_obj.decide(frame_b64, goal, history)
        if not actions:
            return CuaProposal(approved=False, reason="后端无候选动作（可能未 opt-in 外发）",
                               source=backend_obj.meta.name)
        record_cua_call(self._auditor, backend_obj.meta, frame_b64,
                        response=str([a.type for a in actions]))
        return CuaProposal(
            actions=[(a.type, a.args) for a in actions],
            approved=True,
            reason=(f"{route.reason}; backend={backend_obj.meta.name}; "
                    f"force_hitl={route.force_hitl}"),
            source=backend_obj.meta.name,
            force_hitl=route.force_hitl,
        )
