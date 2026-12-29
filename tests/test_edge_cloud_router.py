"""P1 步级端云决策内核：保守零变化、步级升级、Advisory、预算与安全不变量。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from foxclaw.core.edge_cloud import EdgeCloudRouter, StepContext
from foxclaw.skills.executor import GovernanceExecutor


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


def _skill(**kw):
    base = dict(id="send_report", execution_backend="",
                execution_backend_authorized=False,
                requires_audit=False, secret_ref="")
    base.update(kw)
    return SimpleNamespace(**base)


def test_conservative_keeps_existing_behavior():
    router = EdgeCloudRouter(_executor("local"), policy="conservative")
    hard = StepContext(conf=0.1, harness_status="BLOCK", retry_count=9)
    d = router.route(hard, _skill())
    assert d.action == "local_act" and d.backend == "local" and d.model_tier == "fast"

    serve_router = EdgeCloudRouter(_executor("serve", "ok"), policy="conservative")
    d2 = serve_router.route(hard, _skill())
    assert d2.action == "serve_act" and d2.backend == "serve" and d2.model_tier == "smart"

    down = EdgeCloudRouter(_executor("serve", "unreachable"), policy="conservative")
    assert down.route(StepContext()).action == "blocked"


def test_balanced_emits_advisory_on_step_signals():
    router = EdgeCloudRouter(_executor("local"), policy="balanced")
    low_conf = router.route(StepContext(conf=0.4, harness_status="PASS"))
    assert low_conf.action == "advisory" and low_conf.backend == "local"
    assert low_conf.model_tier == "smart"

    warn = router.route(StepContext(conf=1.0, harness_status="WARN"))
    assert warn.action == "advisory"

    retry = router.route(StepContext(conf=1.0, retry_count=2))
    assert retry.action == "advisory"

    assert router.route(StepContext()).action == "local_act"


def test_escalate_requires_executor_allowance_and_budget():
    router = EdgeCloudRouter(_executor("auto", "ok"), policy="performance", cloud_ratio_max=1.0)
    d = router.route(StepContext(conf=0.4, retry_count=1, step_budget=3, bytes_out=1024))
    assert d.action == "escalate" and d.backend == "serve"
    assert d.decision_id

    over_bytes = router.route(StepContext(conf=0.4, bytes_out=65 * 1024))
    assert over_bytes.action == "advisory" and over_bytes.backend == "serve"

    no_budget = router.route(StepContext(conf=0.4, step_budget=0))
    assert no_budget.action == "advisory"

    local_only = EdgeCloudRouter(_executor("local"), policy="performance", cloud_ratio_max=1.0)
    assert local_only.route(StepContext(conf=0.1, retry_count=5)).action == "advisory"


def test_cloud_ratio_cap_blocks_further_escalation():
    router = EdgeCloudRouter(_executor("auto", "ok"), policy="performance", cloud_ratio_max=0.3)
    first = router.route(StepContext(conf=0.1, step_budget=3))
    assert first.action == "escalate"
    for _ in range(5):
        router.route(StepContext(conf=1.0, harness_status="PASS"))
    capped = router.route(StepContext(conf=0.1, step_budget=3))
    assert capped.action == "advisory" and capped.backend == "serve"


def test_security_invariants_cannot_be_bypassed():
    assert EdgeCloudRouter(_executor("serve", "ok"), policy="performance").route(
        StepContext(), _skill(secret_ref="vault:k")).action == "blocked"

    bare = EdgeCloudRouter(None, policy="performance")
    assert bare.route(StepContext(), _skill(requires_audit=True)).action == "blocked"
    assert bare.route(StepContext(), _skill()).action == "local_act"

    audited_local = EdgeCloudRouter(_executor("local"), policy="performance").route(
        StepContext(conf=0.1), _skill(requires_audit=True))
    assert audited_local.action == "blocked"


def test_policy_env_and_invalid_value(monkeypatch):
    monkeypatch.setenv("FOXCLAW_EDGE_CLOUD_POLICY", "balanced")
    assert EdgeCloudRouter().policy == "balanced"
    monkeypatch.setenv("FOXCLAW_EDGE_CLOUD_POLICY", "bogus")
    with pytest.raises(ValueError, match="FOXCLAW_EDGE_CLOUD_POLICY"):
        EdgeCloudRouter()


def test_attach_blocks_secret_skill_dict_and_allows_normal_skill():
    from foxclaw.core.edge_cloud import current_decision_id
    from foxclaw.skills.lifecycle import HookManager

    hooks = HookManager()
    router = EdgeCloudRouter(_executor("serve", "ok"), policy="performance")
    router.attach(hooks)
    res = hooks.fire("before_tool_call", "send_report",
                     {"skill": {"id": "send_report", "secret_ref": "vault:k"}})
    assert res.blocked is True and res.reason
    assert current_decision_id.get() == ""
    res2 = hooks.fire("before_tool_call", "write_report", {
        "skill": {"id": "write_report", "secret_ref": "",
                  "requires_audit": False}})
    assert res2.blocked is False

    local = EdgeCloudRouter(_executor("local"), policy="performance")
    hooks2 = HookManager()
    local.attach(hooks2)
    res3 = hooks2.fire("before_tool_call", "audit_report", {
        "skill": {"id": "audit_report", "secret_ref": "",
                  "requires_audit": True}})
    assert res3.blocked is True


def test_attach_writes_decision_to_thoughtchain(tmp_path):
    from foxclaw.core.thought_chain import ThoughtChain, ThoughtNode
    from foxclaw.skills.lifecycle import HookManager

    hooks = HookManager()
    chain = ThoughtChain(str(tmp_path / "tc.db"))
    node = ThoughtNode.create("s1", "office", "tool_use", "写周报", 0.9, [], [], "PASS")
    chain.add_node(node)

    router = EdgeCloudRouter(_executor("local"), policy="balanced")
    router.attach(hooks, thought_chain=chain)
    hooks.fire("before_tool_call", "write_report",
               {"skill_id": "write_report", "conf": 0.3, "node_id": node.id})

    saved = chain.get_node(node.id)
    assert saved.metadata["edge_cloud"]["action"] == "advisory"
    assert saved.metadata["edge_cloud"]["policy"] == "balanced"


def test_capability_view_reads_executor_and_model_router():
    from foxclaw.core.edge_cloud import CloudCapabilityView
    view = CloudCapabilityView(executor=_executor("auto", "ok"),
                               model_router=SimpleNamespace(provider="deepseek"))
    snap = view.snapshot()
    assert snap.available and snap.reason == ""
    assert snap.serve_health == "ok" and snap.executor_mode == ""
    assert snap.providers == ("deepseek",)
    assert snap.to_dict()["providers"] == ["deepseek"]
    stub = CloudCapabilityView(model_router=SimpleNamespace(provider="stub")).snapshot()
    assert stub.providers == ()


@pytest.mark.parametrize("flag,reason,action", [
    ("offline", "offline", "local_only"),
    ("quota_exhausted", "quota", "defer"),
    ("rate_limited", "rate_limited", "defer"),
    ("budget_exhausted", "budget_exhausted", "fast_only"),
])
def test_five_degrade_reasons(flag, reason, action):
    from foxclaw.core.edge_cloud import CloudCapabilityView, degrade_action
    assert degrade_action(reason) == action
    assert degrade_action(reason, safety_critical=True) == "blocked"

    ex = _executor("auto", "ok")
    view = CloudCapabilityView(executor=ex, **{flag: True})
    router = EdgeCloudRouter(ex, policy="performance", cloud_ratio_max=1.0,
                             capability_view=view)
    d = router.route(StepContext(conf=0.1, retry_count=1, step_budget=3))
    assert d.action == "local_act" and d.backend == "local" and d.model_tier == "fast"
    assert d.degraded is True
    assert f"degraded:{reason}/{action}" in d.reason

    critical = router.route(StepContext(conf=0.1), _skill(requires_audit=True))
    assert critical.action == "blocked" and critical.degraded is True


def test_unavailable_capability_from_serve_health():
    from foxclaw.core.edge_cloud import CloudCapabilityView
    ex = _executor("serve", "unreachable")
    view = CloudCapabilityView(executor=ex)
    snap = view.snapshot()
    assert not snap.available and snap.reason == "unavailable"
    router = EdgeCloudRouter(ex, policy="performance", capability_view=view)
    assert router.route(StepContext()).action == "blocked"
