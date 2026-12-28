"""CUA 遮罩 / 审计留痕 / RevealActuator 原语。"""
import base64
import io

from foxclaw.desktop.cua_mask import (
    auto_sensitive_regions, mask_sensitive_regions, merge_regions, _sha256_b64,
)
from foxclaw.desktop.cua_evidence import record_cua_call
from foxclaw.desktop.cua_backends import BackendMeta
from foxclaw.desktop.reveal import plan_reveal


def _solid_png(color=(255, 0, 0), size=(20, 20)) -> str:
    from PIL import Image
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _pixels(b64: str):
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")


def test_mask_changes_only_target_region():
    src = _solid_png((255, 0, 0))
    out = mask_sensitive_regions(src, [{"x": 0, "y": 0, "width": 10, "height": 10}],
                                 fill=(0, 0, 0))
    assert out["masked"] is True and out["regions"] == 1
    img = _pixels(out["image"])
    assert img.getpixel((2, 2)) == (0, 0, 0)      # 遮罩区变黑
    assert img.getpixel((15, 15)) == (255, 0, 0)  # 区外不变
    assert out["sha256_before"] != out["sha256_after"]


def test_mask_no_regions_still_valid_png():
    src = _solid_png()
    out = mask_sensitive_regions(src, [])
    assert out["masked"] is True and out["regions"] == 0
    assert _pixels(out["image"]).size == (20, 20)


def test_mask_bad_input_fail_closed():
    out = mask_sensitive_regions("not-base64!!", [{"x": 0, "y": 0, "width": 5, "height": 5}])
    assert out["masked"] is False and out["regions"] == 0
    assert "失败" in out["reason"] or "不可用" in out["reason"]


def test_sha256_b64_stable():
    src = _solid_png()
    assert _sha256_b64(src) == _sha256_b64(src)
    assert _sha256_b64(src) != _sha256_b64(_solid_png((0, 255, 0)))


def test_auto_sensitive_regions_from_uia_only_masks_sensitive_inputs():
    tree = {"ok": True, "elements": [
        {"index": 0, "type": "Edit", "name": "用户名", "rect": [0, 0, 10, 10]},
        {"index": 1, "type": "Edit", "name": "密码", "rect": [0, 20, 30, 12],
         "is_password": True},
        {"index": 2, "type": "Edit", "name": "银行卡号", "rect": [0, 40, 30, 12]},
        {"index": 3, "type": "Button", "name": "支付密码提示", "rect": [0, 60, 20, 10]},
        {"index": 4, "type": "Edit", "name": "密码", "rect": [0, 0, 0, 0]},
        {"index": 5, "type": "Edit", "name": "验证码", "rect": [5, 80, 20, 10],
         "is_password": False},
    ]}
    regions = auto_sensitive_regions(tree)
    assert [(r["x"], r["y"], r["width"], r["height"]) for r in regions] == [
        (0, 20, 30, 12), (0, 40, 30, 12), (5, 80, 20, 10)]
    assert all(r["source"] == "uia_auto" for r in regions)
    assert auto_sensitive_regions({"ok": False, "elements": tree["elements"]}) == []
    merged = merge_regions(
        [{"x": 0, "y": 20, "width": 30, "height": 12, "action": "redact"}],
        regions,
    )
    assert len(merged) == 3
    assert merged[0]["action"] == "redact"


def test_cloud_backend_applies_auto_and_manual_mask(monkeypatch):
    from foxclaw.desktop.cua_api_backends import build_backend

    monkeypatch.delenv("FOXCLAW_CUA_AUTO_MASK", raising=False)
    seen = []

    def caller(system, messages, images=None):
        seen.append(images[0]["data"])
        return '[{"action":"click","x":1,"y":2}]'

    uia = {"ok": True, "elements": [
        {"type": "Edit", "name": "密码", "rect": [0, 0, 10, 10],
         "is_password": True}]}
    backend = build_backend("claude-cua", caller, allow_cloud=True,
                            sensitive_regions=[{"x": 10, "y": 10, "width": 5, "height": 5}],
                            observe_uia=lambda: uia)
    assert backend.decide(_solid_png((255, 0, 0)), "打开设置")
    img = _pixels(seen[0])
    assert img.getpixel((2, 2)) == (0, 0, 0)    # UIA 自动识别密码框
    assert img.getpixel((12, 12)) == (0, 0, 0)  # 手填区域同时生效
    assert img.getpixel((18, 18)) == (255, 0, 0)

    monkeypatch.setenv("FOXCLAW_CUA_AUTO_MASK", "0")
    seen.clear()
    assert backend.decide(_solid_png((255, 0, 0)), "打开设置")
    img2 = _pixels(seen[0])
    assert img2.getpixel((2, 2)) == (255, 0, 0)
    assert img2.getpixel((12, 12)) == (0, 0, 0)


class CapturingAuditor:
    def __init__(self):
        self.records = []

    def record(self, **kwargs):
        self.records.append(kwargs)
        return kwargs.get("decision_id") or "did-test"


def test_record_cua_call_writes_audit_with_hashes():
    auditor = CapturingAuditor()
    meta = BackendMeta("claude-cua", "https://api.anthropic.com", "us-east",
                       local=False, tier="strongest", version="2026-05")
    did = record_cua_call(auditor, meta, screenshot_b64="frame", response="answer")
    assert did == "did-test" and len(auditor.records) == 1
    rec = auditor.records[0]
    assert rec["layer"] == "cua" and rec["action"] == "cua_api_call"
    assert rec["detail"]["backend"] == "claude-cua"
    assert rec["detail"]["region"] == "us-east"
    assert rec["detail"]["version"] == "2026-05"
    assert rec["detail"]["screenshot_hash"] and rec["detail"]["response_hash"]


def test_record_cua_call_no_auditor_is_noop():
    assert record_cua_call(None, BackendMeta("x", "", "", True), "f", "r") == ""


def test_reveal_scroll_is_executable_desktop_actions():
    plan = plan_reveal("scroll", x=5, y=6, steps=3)
    assert [a.type for a in plan.actions] == ["mouse:scroll"] * 3
    assert plan.actions[0].args == {"x": 5, "y": 6, "dx": 0, "dy": 360}
    assert all(a.channel == "gui" for a in plan.actions)


def test_reveal_scroll_up_and_hover_and_expand():
    assert plan_reveal("scroll", direction="up").actions[0].args["dy"] == -360
    assert plan_reveal("hover", x=3, y=4).actions[0].type == "mouse:move"
    assert plan_reveal("expand", locator="btn").actions[0].type == "ui:expand"


def test_reveal_wait_has_no_action_only_delay():
    plan = plan_reveal("wait", steps=5)
    assert plan.actions == [] and plan.delay_seconds == 5.0


def test_reveal_unknown_strategy_is_empty_fail_closed():
    plan = plan_reveal("teleport")
    assert plan.actions == []
