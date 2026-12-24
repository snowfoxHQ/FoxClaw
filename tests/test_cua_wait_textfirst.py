"""阶段3：只读有界 wait_until 与文本优先 CUA 后端（截图兜底，云端不扩面）。"""
import base64
import io

import pytest

from foxclaw.desktop.cua_api_backends import build_backend, default_registry
from foxclaw.desktop.cua_backend_engine import BackendEngine
from foxclaw.desktop.cua_backends import BackendRegistry
from foxclaw.desktop.cua_commands import parse_command_line
from foxclaw.desktop.cua_runtime import CuaRuntime, parse_command_lines
from foxclaw.desktop.cua_wait import (match_condition, normalize_condition,
                                      wait_until)
from foxclaw.desktop.frame_stream import FrameStream
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.cua_stream import cua_stream_act
from foxclaw.skills.observation import ObservationRules, evaluate_observation

pytestmark = pytest.mark.anyio


def _uia(*elements):
    return {"ok": True, "elements": list(elements)}


def _ocr(text: str):
    return {"ok": True, "text": text, "lines": [{"text": text}]}


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


async def test_wait_condition_normalization_and_matching():
    cond, err = normalize_condition({"kind": "text", "contains": "保存成功"})
    assert err == "" and cond["source"] == "both"
    assert normalize_condition({"kind": "text", "contains": ""})[1]
    assert normalize_condition({"kind": "text", "contains": "a.*b"})[0]["contains"] == "a.*b"
    assert normalize_condition({"kind": "regex", "pattern": ".*"})[1]
    assert normalize_condition({"kind": "text", "contains": "x" * 200})[1]
    assert normalize_condition({"kind": "text", "contains": "x", "source": "bad"})[1]
    hit = match_condition(cond, ocr=_ocr("文件已保存成功"))
    assert hit and hit["matched"] is True
    assert match_condition(cond, ocr=_ocr("仍在保存")) is None
    absent, _ = normalize_condition({"kind": "absent", "contains": "加载中"})
    assert match_condition(absent, ocr=_ocr("就绪"))
    assert match_condition(absent, ocr=_ocr("加载中")) is None
    elem, _ = normalize_condition({"kind": "element", "name": "确定"})
    hit = match_condition(elem, uia=_uia({"index": 3, "name": "确定", "type": "Button",
                                          "automation_id": "btn.ok"}))
    assert hit and hit["index"] == 3 and hit["ref"].startswith("uia:")


async def test_wait_until_matches_timeout_error_and_cancel():
    clock = _Clock()
    seen = {"n": 0}

    def perceive(src):
        seen["n"] += 1
        return _ocr("已就绪") if seen["n"] >= 3 else _ocr("加载中")

    cond = {"kind": "text", "contains": "已就绪", "source": "ocr"}
    res = await wait_until(cond, perceive=perceive, timeout=5.0, interval=0.1,
                           max_polls=5, now_fn=clock, sleep_fn=lambda s: _tick(clock, s))
    assert res["ok"] is True and res["status"] == "matched" and res["polls"] == 3
    assert '<untrusted source="ocr"' in res["wrapped"]
    assert res["authorization_effect"] == "none" and res["terminal_effect"] == "none"

    clock2 = _Clock()
    r2 = await wait_until(cond, perceive=lambda s: _ocr("未就绪"), timeout=0.3,
                          interval=0.1, max_polls=3, now_fn=clock2,
                          sleep_fn=lambda s: _tick(clock2, s))
    assert r2["ok"] is False and r2["status"] == "timeout" and r2["polls"] == 3

    r3 = await wait_until(cond, perceive=lambda s: {"ok": False},
                          timeout=0.3, interval=0.1, max_polls=2,
                          now_fn=_Clock(), sleep_fn=lambda s: _noop())
    assert r3["status"] == "perceive_error"
    r4 = await wait_until(cond, perceive=lambda s: _ocr("已就绪"),
                          cancel_check=lambda: True, max_polls=2)
    assert r4["status"] == "cancelled"


async def _tick(clock, delta):
    clock.t += delta


async def _noop():
    return None


def test_parse_wait_commands_and_reject_malformed():
    c = parse_command_line('wait_for "保存成功"')
    assert c.kind == "wait_until" and c.args["condition"] == {
        "kind": "text", "contains": "保存成功", "source": "both"}
    c = parse_command_line('wait_gone "加载中"')
    assert c.args["condition"]["kind"] == "absent"
    c = parse_command_line('wait_element "确定"')
    assert c.args["condition"]["kind"] == "element"
    for bad in ("wait_for", "wait_for nope", 'wait_for ""', 'wait_element ""'):
        assert parse_command_line(bad).kind == "invalid"


class _Boundary:
    def __init__(self):
        self.calls = []

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        return {"ok": True}


async def test_stream_wait_until_matched_then_action_else_stops():
    boundary = _Boundary()
    state = {"txt": "加载中"}

    async def wait_fn(cond, *, cancel_check=None):
        for _ in range(2):
            if cancel_check and cancel_check():
                return {"ok": False, "status": "cancelled"}
            if cond["contains"] in state["txt"]:
                return {"ok": True, "status": "matched", "polls": 1,
                        "wrapped": '<untrusted source="ocr">ok</untrusted>'}
            state["txt"] = "已就绪"
        return {"ok": False, "status": "timeout"}

    cmds, _ = parse_command_lines(script='wait_for "已就绪"\nclick 1 2\n')
    out = await cua_stream_act(boundary, cmds, plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", wait_fn=wait_fn)
    assert out["status"] == "executed" and [c[0] for c in boundary.calls] == ["mouse:click"]
    assert any(t["event"] == "wait_matched" for t in out["trace"])

    boundary2 = _Boundary()
    cmds2, _ = parse_command_lines(script='wait_for "永不出现"\nclick 1 2\n')
    out2 = await cua_stream_act(boundary2, cmds2, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1",
                                wait_fn=lambda c, **kw: {"ok": False, "status": "timeout"})
    assert out2["status"] == "timeout" and boundary2.calls == []

    out3 = await cua_stream_act(_Boundary(), cmds2, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1")
    assert out3["status"] == "wait_unavailable"


async def test_runtime_wires_wait_fn_into_api_stream(monkeypatch):
    import foxclaw.api as _api
    from foxclaw.api.routes.desktop import CuaStreamPayload, desktop_cua_stream
    from foxclaw.desktop.frame_stream import FrameStore

    boundary = _Boundary()
    store = FrameStore()
    rec = type("Rec", (), {"frame_id": "f1", "decision_id": "d1", "lease_id": "L1"})()
    store.put(rec)
    stream = type("S", (), {"resolve_authorized_frame": lambda self, fid, decision_id="": rec})()
    called = []

    async def wait_fn(cond, *, cancel_check=None):
        called.append(cond)
        return {"ok": True, "status": "matched", "polls": 1, "wrapped": "w"}

    rt = CuaRuntime(desktop_act=boundary, frame_stream=stream, wait_fn=wait_fn)
    monkeypatch.setattr(_api, "os_instance",
                        lambda: type("OS", (), {"frame_stream": stream,
                                                "cua_runtime": rt})())
    out = await desktop_cua_stream(CuaStreamPayload(
        frame_id="f1", commands=['wait_for "保存"', "click 1 2"], mode="drive"))
    assert out["status"] == "executed" and called[0]["contains"] == "保存"
    assert [c[0] for c in boundary.calls] == ["mouse:click"]


def test_text_first_local_backend_uses_ui_ocr_and_falls_back_to_screenshot():
    calls = []

    def caller(system, messages, images=None):
        calls.append((messages, images))
        return '[{"action":"scroll","dy":1}]'

    obs = {"uia": _uia({"index": 1, "name": "确定", "type": "Button",
                        "automation_id": "btn.ok"}),
           "ocr": _ocr("余额 100")}
    local = build_backend("local", caller, text_first=True, observe_text=lambda: obs)
    actions = local.decide("FAKEPNG", "查看余额")
    assert actions and calls[0][1] == []
    assert '<untrusted source="uia"' in calls[0][0][0]["content"]
    assert "余额 100" in calls[0][0][0]["content"] and "确定" in calls[0][0][0]["content"]

    empty = build_backend("local", caller, text_first=True,
                          observe_text=lambda: {"uia": {"ok": False}, "ocr": {"ok": False}})
    empty.decide("FAKEPNG", "查看余额")
    assert calls[1][1] == [{"media_type": "image/png", "data": "FAKEPNG"}]

    # 云端后端即使打开 text_first 也不发送文本，仍走遮罩截图路径
    cloud_calls = []

    def cloud_caller(system, messages, images=None):
        cloud_calls.append((messages, images))
        return "[]"

    buf = io.BytesIO()
    from PIL import Image
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
    png = base64.b64encode(buf.getvalue()).decode("ascii")
    cloud = build_backend("claude-cua", cloud_caller, allow_cloud=True,
                          text_first=True, observe_text=lambda: obs)
    cloud.decide(png, "查看余额")
    assert cloud_calls[0][1] and "余额 100" not in cloud_calls[0][0][0]["content"]
    assert cloud_calls[0][1][0]["data"]  # 云端仍走截图路径且不发送 UIA/OCR 文本


def test_text_first_env_and_registry_only_enable_local(monkeypatch):
    monkeypatch.setenv("FOXCLAW_CUA_TEXT_FIRST", "1")
    reg = default_registry(lambda *a, **k: "[]",
                           allow_cloud=True,
                           observe_text=lambda: {"uia": _uia(), "ocr": _ocr("hi")})
    assert reg.get("local")._text_first is True
    assert reg.get("claude-cua")._text_first is True  # 但 decide() 内对云端强制不用文本
    engine = BackendEngine(reg)
    assert engine.active() is True
