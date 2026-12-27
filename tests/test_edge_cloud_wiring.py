"""P7 主链接线：真实 Foxclaw 实例装配、共享 hooks、审计与 decision_id 关联。"""
from __future__ import annotations

import asyncio
import json

from foxclaw.core.edge_cloud import current_decision_id


def _make_os(tmp_path, monkeypatch):
    monkeypatch.setenv("FOXCLAW_SKIP_DOTENV", "1")
    monkeypatch.setenv("FOXCLAW_EMBEDDING_MODEL", "foxclaw-nonexistent-fast")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HKC_EMBEDDING", "stub")
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_POLICY", raising=False)
    from foxclaw import Foxclaw
    return Foxclaw(data_dir=tmp_path)


def test_wiring_components_and_default_no_behavior_change(tmp_path, monkeypatch):
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_ADVISORY", raising=False)
    os_inst = _make_os(tmp_path, monkeypatch)
    try:
        assert os_inst.edge_cloud_router is not None
        assert os_inst.edge_cloud_audit is not None
        assert os_inst.edge_cloud_router.policy == "conservative"
        assert not hasattr(os_inst, "edge_cloud_advisory")
        names = {h.name for h in os_inst.skill_adapter.hooks._hooks}
        assert "edge_cloud_step_router" in names
        assert "edge_cloud_clear_decision" in names
        for ag in os_inst._agents.values():
            assert ag.hooks is os_inst.skill_adapter.hooks
    finally:
        asyncio.run(os_inst.aclose())


def test_wiring_audit_and_decision_link(tmp_path, monkeypatch):
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_ADVISORY", raising=False)
    os_inst = _make_os(tmp_path, monkeypatch)
    try:
        hooks = os_inst.skill_adapter.hooks
        assert current_decision_id.get() == ""
        hooks.fire("before_tool_call", "write_report",
                   {"skill_id": "write_report", "conf": 0.9})
        did = current_decision_id.get()
        assert did
        assert os_inst.edge_cloud_router.recent[-1].decision_id == did

        rec = os_inst.token_meter.measure_call(
            system="s", messages=[], output="ok",
            provider="stub", model="stub")
        assert rec.decision_id == did

        rows = [json.loads(line) for line in
                (tmp_path / "edge_cloud.jsonl").read_text(
                    encoding="utf-8").strip().splitlines()]
        assert rows and rows[-1]["decision_id"] == did
        assert rows[-1]["backend"] == "local"

        hooks.fire("on_error", "write_report", {})
        assert current_decision_id.get() == ""
    finally:
        asyncio.run(os_inst.aclose())


def test_wiring_advisory_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("FOXCLAW_EDGE_CLOUD_ADVISORY", "1")
    monkeypatch.setenv("FOXCLAW_EDGE_CLOUD_POLICY", "balanced")
    os_inst = _make_os(tmp_path, monkeypatch)
    try:
        assert os_inst.edge_cloud_advisory is not None
        assert os_inst.edge_cloud_advisory.enabled is True
        names = {h.name for h in os_inst.skill_adapter.hooks._hooks}
        assert "edge_cloud_advisory" in names
        result = os_inst.skill_adapter.hooks.fire(
            "agent_start", "", {"task": "写周报", "agent_id": "office"})
        assert result.additional_context is None
        assert result.blocked is False
    finally:
        asyncio.run(os_inst.aclose())
