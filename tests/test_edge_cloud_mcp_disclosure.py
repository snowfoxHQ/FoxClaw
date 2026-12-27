"""P5 MCP 只读预演工具与 CUA 元素级最小披露。"""
from __future__ import annotations

import base64
import io

from foxclaw.desktop.cua_api_backends import build_backend
from foxclaw.desktop.cua_mask import minimal_disclosure
from foxclaw.mcp_server import build_foxclaw_mcp


def _png(color=(20, 40, 80), size=(16, 16)) -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _Caller:
    def __init__(self, reply='[{"action":"wait"}]'):
        self.reply = reply
        self.calls = []

    def __call__(self, system, messages, images=None):
        self.calls.append((system, messages, images))
        return self.reply


def test_mcp_edge_cloud_plan_is_readonly():
    mcp = build_foxclaw_mcp(lambda: None, expose_agents=False)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "edge_cloud_plan")
    fn = tool.fn
    d = fn(conf=0.4, agent_id="finance")
    assert d["decision_id"] and d["backend"] in ("local", "serve", "blocked")
    assert d["policy"] in ("conservative", "balanced", "performance")


def test_minimal_disclosure_keep_abstract_redact():
    img = _png()
    regions = [
        {"x": 0, "y": 0, "width": 4, "height": 4, "action": "keep"},
        {"x": 4, "y": 0, "width": 4, "height": 4, "action": "abstract"},
        {"x": 8, "y": 0, "width": 4, "height": 4, "action": "redact"},
    ]
    out = minimal_disclosure(img, regions)
    assert out["masked"] is True
    assert (out["kept"], out["abstracted"], out["redacted"]) == (1, 1, 1)
    assert out["regions"] == 3
    assert out["sha256_before"] != out["sha256_after"]


def test_minimal_disclosure_fail_closed_on_bad_image():
    out = minimal_disclosure("not-a-valid-base64-image")
    assert out["masked"] is False and out["reason"]
    assert out["image"] == "not-a-valid-base64-image"


def test_closed_backend_uses_element_level_disclosure_when_opted_in():
    img = _png()
    regions = [{"x": 0, "y": 0, "width": 4, "height": 4, "action": "keep"}]
    expected = minimal_disclosure(img, regions)
    caller = _Caller()
    backend = build_backend("gpt-cua", caller, allow_cloud=True, sensitive_regions=regions)
    acts = backend.decide(img, "打开设置")
    assert len(caller.calls) == 1 and acts == []
    sent = caller.calls[0][2][0]["data"]
    assert sent == expected["image"]


def test_closed_backend_refuses_without_opt_in():
    caller = _Caller()
    backend = build_backend("claude-cua", caller, allow_cloud=False,
                            sensitive_regions=[{"x": 0, "y": 0, "width": 4,
                                                "height": 4, "action": "keep"}])
    assert backend.decide(_png(), "打开设置") == []
    assert caller.calls == []
