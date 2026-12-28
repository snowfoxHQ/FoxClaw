"""P2 Advisory 通道：云端只给建议，端侧保留执行权，失败不中断链路。"""
from __future__ import annotations

from foxclaw.core.edge_cloud import EdgeCloudRouter
from foxclaw.core.edge_cloud_advisory import ADVISORY_TAG, Advisory, AdvisoryChannel
from foxclaw.skills.executor import GovernanceExecutor
from foxclaw.skills.lifecycle import HookManager


class _FakeServe:
    def __init__(self, health="ok"):
        self.health_status = health

    def call_tool(self, name, args):
        if name == "serve_health":
            return {"structured": {"status": self.health_status}}
        return {"structured": {"status": "pending", "contract_id": "c-1"}}


def _executor(mode="auto", health="ok"):
    ex = GovernanceExecutor(
        backend=mode,
        serve_url="https://serve.example/mcp",
        token="test-secret",
        client=_FakeServe(health),
        start_monitor=False,
    )
    ex.probe()
    return ex


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_ADVISORY", raising=False)
    called = []
    ch = AdvisoryChannel(advisor=lambda task, agent_id="": called.append(task) or {"text": "x"})
    assert ch.request("分析季度报告", conf=0.2) is None
    assert called == []


def test_advisory_injects_context_without_blocking_or_executing():
    executed = []
    def advisor(task, agent_id=""):
        executed.append((task, agent_id))
        return {"text": "先核对上季度口径", "confidence": 0.9}

    router = EdgeCloudRouter(_executor("local"), policy="balanced")
    ch = AdvisoryChannel(advisor=advisor, router=router, enabled=True)
    hooks = HookManager()
    ch.attach(hooks)
    result = hooks.fire("agent_start", "", {"task": "写季度财务报告", "agent_id": "finance"})

    assert result.blocked is False
    assert result.modified_args is None
    assert ADVISORY_TAG in result.additional_context
    assert "先核对上季度口径" in result.additional_context
    assert "confidence=0.90" in result.additional_context
    assert executed == [("写季度财务报告", "finance")]
    assert ch.recent[-1]["confidence"] == 0.9


def test_sensitive_and_unmasked_inputs_never_leave_device():
    calls = []
    ch = AdvisoryChannel(
        advisor=lambda task, agent_id="": calls.append(task) or Advisory("建议", 0.8),
        router=EdgeCloudRouter(_executor("local"), policy="performance"),
        enabled=True,
    )
    for kw in ({"sensitive": True}, {"unmasked_screenshot": True}, {"secret_ref": "vault:k"}):
        assert ch.request("分析数据", conf=0.1, **kw) is None
    assert calls == []


def test_advisor_failure_does_not_break_chain():
    def broken(task, agent_id=""):
        raise RuntimeError("cloud unreachable")

    ch = AdvisoryChannel(
        advisor=broken,
        router=EdgeCloudRouter(_executor("local"), policy="balanced"),
        enabled=True,
    )
    hooks = HookManager()
    ch.attach(hooks)
    result = hooks.fire("agent_start", "", {"task": "写周报", "conf": 0.1})
    assert result.additional_context is None
    assert result.blocked is False
    assert any(e.get("error") for e in hooks.audit_log)


def test_blocked_route_does_not_request_advisory():
    from types import SimpleNamespace
    calls = []
    ch = AdvisoryChannel(
        advisor=lambda task, agent_id="": calls.append(task) or "建议",
        router=EdgeCloudRouter(None, policy="balanced"),
        enabled=True,
    )
    blocked_skill = SimpleNamespace(secret_ref="vault:k", requires_audit=True)
    assert ch.request("写周报", conf=0.99, harness_status="PASS", skill=blocked_skill) is None
    assert calls == []


def test_degraded_decision_does_not_call_cloud_advisor():
    from types import SimpleNamespace
    from foxclaw.core.edge_cloud import StepDecision

    calls = []
    router = SimpleNamespace(route=lambda *a, **k: StepDecision(
        "local_act", "local", "fast", "degraded", True, "d1", "balanced"))
    ch = AdvisoryChannel(
        advisor=lambda task, agent_id="": calls.append(task) or "建议",
        router=router, enabled=True)
    assert ch.request("写周报", conf=0.1) is None
    assert calls == []


def test_normalization_truncates_and_clamps():
    ch = AdvisoryChannel(
        advisor=lambda task, agent_id="": {"text": "x" * 5000, "confidence": 9.0},
        router=EdgeCloudRouter(_executor("local"), policy="balanced"),
        enabled=True,
        max_chars=100,
    )
    adv = ch.request("任务", conf=0.1)
    assert adv is not None and len(adv.text) == 100 and adv.confidence == 1.0
