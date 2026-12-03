"""R1: 工具 schema 分级加载与预算计入。"""
from __future__ import annotations

from types import SimpleNamespace

from foxclaw.core.tools import (
    default_registry,
    public_schema,
)


def test_registry_tier_metadata():
    reg = default_registry()
    assert reg.tier_of("recall_memory") == "core"
    assert reg.tier_of("desktop_act") == "core"
    for name in ("screen_capture", "window_list", "ui_tree", "ocr"):
        assert reg.tier_of(name) == "on_demand", name
    assert "ui_tree" in reg.on_demand_names()
    assert "recall_memory" not in reg.on_demand_names()


def test_schemas_all_by_default():
    reg = default_registry()
    names = {s["function"]["name"] for s in reg.schemas()}
    assert names == {"recall_memory", "desktop_act", "screen_capture",
                     "window_list", "ui_tree", "ocr"}


def test_schemas_core_only():
    reg = default_registry()
    names = {s["function"]["name"] for s in reg.schemas(tier="core")}
    assert names == {"recall_memory", "desktop_act"}


def test_schemas_by_names():
    reg = default_registry()
    names = {s["function"]["name"] for s in reg.schemas(names=["ui_tree", "ocr"])}
    assert names == {"ui_tree", "ocr"}


def test_no_internal_metadata_leaks_to_provider():
    reg = default_registry()
    for s in reg.schemas():
        assert all(not k.startswith("_") for k in s), s.keys()
    raw = public_schema({"type": "function", "_tier": "core"})
    assert raw == {"type": "function"}


def test_schema_tokens_counted():
    reg = default_registry()
    all_tokens = reg.schema_tokens(reg.schemas())
    core_tokens = reg.schema_tokens(reg.schemas(tier="core"))
    assert all_tokens > core_tokens > 0


def test_discover_tools_loads_on_demand(monkeypatch):
    from foxclaw.agents.mixins.tool_exec import _invoke_tool

    agent = SimpleNamespace()
    r = _invoke_tool(agent, "discover_tools", {"names": ["ui_tree", "ocr"]})
    assert "已加载工具" in r
    assert agent._discovered_tools == {"ui_tree", "ocr"}

    r2 = _invoke_tool(agent, "discover_tools", {"names": ["recall_memory", "unknown"]})
    assert "未加载工具" in r2
    assert agent._discovered_tools == {"ui_tree", "ocr"}, "未拒绝非按需工具"


def test_discover_tools_bad_shape():
    from foxclaw.agents.mixins.tool_exec import _invoke_tool
    r = _invoke_tool(SimpleNamespace(), "discover_tools", {"names": "ui_tree"})
    assert "必须是数组" in r


def test_tool_deny_applies_to_all_tiers(monkeypatch):
    monkeypatch.setenv("FOXCLAW_TOOL_DENY", "ocr")
    reg = default_registry()
    assert "ocr" not in reg.on_demand_names()
    assert "ocr" not in {s["function"]["name"] for s in reg.schemas()}
