"""端云协同决策审计查询与 dry-run 路由预演。"""
from __future__ import annotations

from fastapi import APIRouter

import foxclaw.api as _api
from foxclaw.core.edge_cloud import EdgeCloudRouter, StepContext

router = APIRouter(prefix="/api/edge-cloud", tags=["edge-cloud"])


def _get_router():
    os_inst = _api.current_os()
    return getattr(os_inst, "edge_cloud_router", None) if os_inst is not None else None


@router.get("/decisions")
def edge_cloud_decisions(limit: int = 100):
    r = _get_router()
    if r is None or getattr(r, "audit", None) is None:
        return {"decisions": [], "stats": {}, "policy": "conservative"}
    return {"decisions": r.audit.recent(limit), "stats": r.audit.stats(), "policy": r.policy}


@router.post("/plan")
def edge_cloud_plan(payload: dict | None = None):
    body = payload or {}
    current = _get_router()
    if current is None:
        current = EdgeCloudRouter()
    probe = EdgeCloudRouter(
        current.executor, policy=current.policy, step_budget=current.step_budget,
        cloud_ratio_max=current.cloud_ratio_max,
        capability_view=current.capability_view)
    ctx = StepContext(
        step_id=str(body.get("step_id") or ""),
        agent_id=str(body.get("agent_id") or ""),
        skill_id=str(body.get("skill_id") or ""),
        conf=float(body.get("conf", 1.0) or 1.0),
        harness_status=str(body.get("harness_status") or "PASS"),
        bytes_out=int(body.get("bytes_out") or 0),
        retry_count=int(body.get("retry_count") or 0),
        step_budget=int(body.get("step_budget", 3) or 3),
    )
    return probe.route(ctx).to_dict()
