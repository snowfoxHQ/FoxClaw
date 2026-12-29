"""P4 决策审计闭环：JSONL 落盘、decision_id 关联、API 入口与三维评测。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from foxclaw.core.edge_cloud import (
    EdgeCloudAudit, EdgeCloudRouter, StepContext, current_decision_id,
)
from foxclaw.core.token_meter import TokenMeter
from foxclaw.skills.lifecycle import HookManager


class _FakeServe:
    def __init__(self, health="ok"):
        self.health_status = health

    def call_tool(self, name, args):
        if name == "serve_health":
            return {"structured": {"status": self.health_status}}
        return {"structured": {"status": "pending", "contract_id": "c-1"}}


def _executor(mode="auto", health="ok"):
    from foxclaw.skills.executor import GovernanceExecutor
    ex = GovernanceExecutor(
        backend=mode, serve_url="https://serve.example/mcp",
        token="test-secret", client=_FakeServe(health), start_monitor=False)
    ex.probe()
    return ex


def test_audit_persists_jsonl_and_stats(tmp_path):
    path = str(tmp_path / "edge_cloud.jsonl")
    audit = EdgeCloudAudit(path=path, max_records=10)
    cloud_router = EdgeCloudRouter(_executor("auto"), policy="balanced",
                                   cloud_ratio_max=1.0, audit=audit)
    local_router = EdgeCloudRouter(_executor("local"), policy="balanced", audit=audit)
    cloud_router.route(StepContext(step_id="s1", conf=0.9, bytes_out=128))
    local_router.route(StepContext(step_id="s2", conf=0.1, bytes_out=4096))

    lines = [json.loads(x) for x in (tmp_path / "edge_cloud.jsonl").read_text(
        encoding="utf-8").strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["step_id"] == "s1" and lines[0]["backend"] == "serve"
    assert lines[1]["step_id"] == "s2" and lines[1]["bytes_out"] == 4096
    assert {r["decision_id"] for r in lines} == {
        d.decision_id for d in list(cloud_router.recent) + list(local_router.recent)}

    stats = audit.stats()
    assert stats["total"] == 2 and stats["cloud_steps"] == 1
    assert stats["cloud_ratio"] == 0.5 and stats["bytes_out_total"] == 4224
    assert len(audit.recent(1)) == 1


def test_token_meter_links_decision_id():
    meter = TokenMeter()
    rec = meter.measure_call(system="s", messages=[{"content": "任务"}], output="答复",
                             provider="deepseek", model="ds", agent_id="finance",
                             decision_id="dec-123")
    assert rec.decision_id == "dec-123"
    assert rec.to_dict()["decision_id"] == "dec-123"

    token = current_decision_id.set("dec-456")
    try:
        auto = meter.measure_call(system="s", messages=[], output="答复",
                                  provider="deepseek", model="ds")
        assert auto.decision_id == "dec-456"
    finally:
        current_decision_id.reset(token)


def test_attach_binds_and_clears_decision_context():
    from foxclaw.core.edge_cloud import AFTER_TOOL_CALL, BEFORE_TOOL_CALL
    hooks = HookManager()
    router = EdgeCloudRouter(_executor("local"), policy="balanced")
    router.attach(hooks)
    assert current_decision_id.get() == ""

    hooks.fire(BEFORE_TOOL_CALL, "write_report", {"conf": 0.2})
    assert current_decision_id.get() == router.recent[-1].decision_id

    hooks.fire(AFTER_TOOL_CALL, "write_report", {})
    assert current_decision_id.get() == ""


def test_api_decisions_and_dry_run_plan():
    from foxclaw.api import app
    client = TestClient(app)
    r = client.get("/api/edge-cloud/decisions")
    assert r.status_code == 200
    assert "decisions" in r.json() and "stats" in r.json()

    p = client.post("/api/edge-cloud/plan", json={"conf": 0.4, "agent_id": "finance"})
    assert p.status_code == 200
    body = p.json()
    assert body["decision_id"] and body["policy"] in ("conservative", "balanced", "performance")
    again = client.get("/api/edge-cloud/decisions").json()
    assert len(again["decisions"]) == len(r.json()["decisions"])


def test_summarize_edge_cloud_three_dimensions():
    from evals.golden.runner import summarize_edge_cloud
    results = [{"id": f"c{i}", "ok": True} for i in range(4)]
    trace = [
        {"backend": "serve", "ok": True, "bytes_out": 100},
        {"backend": "serve", "ok": False, "bytes_out": 200},
        {"backend": "local", "ok": True, "bytes_out": 0},
        {"backend": "local", "ok": True, "bytes_out": 0},
    ]
    ec = summarize_edge_cloud(results, trace, total_cost=0.4)
    assert ec["steps"] == 4 and ec["cloud_steps"] == 2
    assert ec["cloud_step_ratio"] == 0.5
    assert ec["cloud_success_rate"] == 0.5 and ec["local_success_rate"] == 1.0
    assert ec["bytes_out_total"] == 300
    assert ec["ci95"] and ec["pass_pow_k"] is not None
    assert ec["cost_per_success"] == 0.1333
    assert summarize_edge_cloud(results, None) is None
