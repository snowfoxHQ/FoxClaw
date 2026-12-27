"""P0 端云协同基线不变量：执行路由、凭证隔离、模型档位、MCP 暴露面与步级挂点。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from foxclaw.core.model_router import _route_tier
from foxclaw.skills.executor import GovernanceExecutor


class _FakeServe:
    def __init__(self, health="ok"):
        self.health_status = health
        self.calls = []

    def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "serve_health":
            return {"structured": {"status": self.health_status}}
        return {"structured": {"status": "pending", "contract_id": "c-1"}}


def _executor(mode, health="ok", strict_downgrade=None):
    ex = GovernanceExecutor(
        backend=mode,
        serve_url="https://serve.example/mcp",
        token="test-secret",
        client=_FakeServe(health),
        strict_downgrade=strict_downgrade,
        start_monitor=False,
    )
    ex.probe()
    return ex


def _skill(**kw):
    base = dict(
        id="send_report",
        execution_backend="",
        execution_backend_authorized=False,
        requires_audit=False,
        secret_ref="",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_three_modes_and_fail_closed():
    assert _executor("local").route(_skill()).backend == "local"
    assert _executor("serve", "ok").route(_skill()).backend == "serve"
    assert _executor("serve", "unreachable").route(_skill()).backend == "blocked"
    assert _executor("auto", "ok").route(_skill()).backend == "serve"

    degraded = _executor("auto", "unreachable", strict_downgrade=False).route(_skill())
    assert degraded.backend == "local" and degraded.degraded is True
    assert _executor("auto", "unreachable", strict_downgrade=True).route(_skill()).backend == "blocked"


def test_requires_audit_never_degrades_to_local():
    audited = _skill(requires_audit=True)
    assert _executor("local").route(audited).backend == "blocked"
    assert _executor("serve", "ok").route(audited).backend == "serve"
    assert _executor("serve", "unreachable").route(audited).backend == "blocked"
    assert _executor("auto", "ok").route(audited).backend == "serve"
    assert _executor("auto", "unreachable").route(audited).backend == "blocked"


def test_secret_ref_never_goes_to_serve_server():
    bound = _skill(secret_ref="vault:api_key",
                   execution_backend="serve", execution_backend_authorized=True)
    assert _executor("serve", "ok").route(bound).backend == "blocked"
    assert _executor("auto", "ok").route(bound).backend == "blocked"

    implicit = _skill(secret_ref="vault:api_key")
    assert _executor("serve", "ok").route(implicit).backend == "blocked"
    assert _executor("auto", "ok").route(implicit).backend == "local"


def test_runtime_mode_switch_requires_two_distinct_principals():
    ex = _executor("serve", "ok")
    with pytest.raises(ValueError, match="两个不同主体"):
        ex.switch_execution_mode(mode="local", reason="r", actor="a", confirm_actor="a")
    assert ex.execution_mode()["mode"] == "serve"

    result = ex.switch_execution_mode(mode="local", reason="r", actor="a", confirm_actor="b")
    assert result["previous"] == "serve"
    assert ex.execution_mode()["source"] == "runtime"
    assert ex.execution_mode_audit()[0]["confirm_actor"] == "b"


@pytest.mark.parametrize("agent,messages,tier", [
    ("supervisor", [{"role": "user", "content": "详细分析季度报告"}], "fast"),
    ("finance", [{"role": "user", "content": "分析这个月的订阅支出"}], "smart"),
    ("office", [{"role": "user", "content": "写周报"}], "fast"),
    ("office", [{"role": "user", "content": "x" * 201}], "smart"),
])
def test_model_route_tier_contract(agent, messages, tier, monkeypatch):
    monkeypatch.delenv("FOXCLAW_ROUTE_DEFAULT_TIER", raising=False)
    assert _route_tier(agent, messages) == tier


def test_mcp_server_default_readonly_tools():
    from foxclaw.mcp_server import build_foxclaw_mcp
    readonly = {t.name for t in build_foxclaw_mcp(lambda: None, False)._tool_manager.list_tools()}
    assert readonly == {"knowledge_search", "knowledge_get", "memory_recall", "edge_cloud_plan"}
    with_agents = {t.name for t in build_foxclaw_mcp(lambda: None, True)._tool_manager.list_tools()}
    assert with_agents == readonly | {"ask_foxclaw"}


def test_step_hook_boundaries_exist():
    from foxclaw.core.thought_chain import ThoughtNode
    from foxclaw.skills.hooks_spec import BLOCKING_HOOKS, CONTEXT_HOOKS, Hooks
    assert BLOCKING_HOOKS == frozenset({Hooks.BEFORE_TOOL_CALL})
    assert CONTEXT_HOOKS == frozenset({Hooks.AGENT_START})
    assert "metadata" in ThoughtNode.__dataclass_fields__
