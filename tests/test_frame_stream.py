"""Phase 1: 观察流租约/帧存储/变化门控、gate_events 扩展、裸帧入口收口、引擎门控。"""
import asyncio
import base64
import io
import time

import pytest

import foxclaw.api as _api
from foxclaw.api.routes.desktop import CuaActPayload, desktop_cua_act
from foxclaw.core.task_context import TaskContext
from foxclaw.desktop.cua_backend_engine import BackendEngine
from foxclaw.desktop.cua_backends import BackendRegistry, BackendMeta
from foxclaw.desktop.frame_stream import (ChangeGate, FrameStore, FrameStream,
                                          scope_capture_kwargs)
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.observation import (ObservationRules, evaluate_observation,
                                       taint_level)


def _png(color=(10, 20, 30), size=(8, 8)) -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _Clock:
    def __init__(self):
        self.wall = 1000.0
        self.mono = 5.0

    def wall_fn(self):
        return self.wall

    def mono_fn(self):
        return self.mono


def _stream(capture, clock, *, rules=None, **kw):
    gate = PolicyGate(observation_evaluator=evaluate_observation)
    if rules is None:
        rules = ObservationRules(allow=["screen:*"])
    return FrameStream(gate, capture, rules=rules, wall_fn=clock.wall_fn,
                       now_fn=clock.mono_fn, **kw)


def test_scope_capture_kwargs_fail_closed():
    assert scope_capture_kwargs("full") == {}
    assert scope_capture_kwargs("region:1:2:3:4") == {
        "region": {"x": 1, "y": 2, "width": 3, "height": 4}}
    assert scope_capture_kwargs("window:记事本") == {"target": "记事本"}
    assert scope_capture_kwargs("app:notepad.exe") == {"target": "notepad.exe"}
    for bad in ("", "region:1:2:0:4", "region:x:2:3:4", "window:", "nope:1"):
        assert scope_capture_kwargs(bad) is None


def test_denied_lease_zero_capture():
    calls = []

    def capture(**kw):
        calls.append(kw)
        return {"ok": True, "image": {"data": _png(), "width": 8, "height": 8,
                                      "format": "png"}}

    clock = _Clock()
    stream = _stream(capture, clock, rules=ObservationRules(allow=["screen:window:ok"]))
    out = stream.open_lease("full")
    assert out["ok"] is False and out["denied"] is True
    assert calls == []
    assert asyncio.run(stream.capture_frame("fake")) is None
    assert calls == []


def test_lease_grant_expiry_revoke_and_taint_inheritance():
    calls = []
    clock = _Clock()

    def capture(**kw):
        calls.append(kw)
        return {"ok": True, "image": {"data": _png(), "width": 8, "height": 8,
                                      "format": "png"}}

    stream = _stream(capture, clock, ttl=10.0, heartbeat_interval=0.0)
    opened = stream.open_lease("window:记事本")
    assert opened["ok"] and opened["decision_id"] and opened["taint"] == taint_level("screen")
    lid = opened["lease_id"]
    rec = asyncio.run(stream.capture_frame(lid))
    assert rec is not None and rec.decision_id == opened["decision_id"]
    assert rec.taint == taint_level("screen") and rec.scope == "window:记事本"
    assert calls[-1] == {"target": "记事本"}
    # public 元数据不含原始图像
    pub = rec.public()
    assert "image_b64" not in pub and "data" not in pub
    assert pub["frame_id"] == rec.frame_id and pub["sha256"]
    assert stream.store.image(rec.frame_id) == rec.image_b64
    assert stream.resolve_authorized_frame(rec.frame_id, opened["decision_id"]) is rec
    assert stream.resolve_authorized_frame(rec.frame_id, "wrong") is None

    # 吊销后不再采集，已存帧也不再可解析
    assert stream.revoke_lease(lid) is True
    assert asyncio.run(stream.capture_frame(lid)) is None
    n_calls = len(calls)
    assert stream.resolve_authorized_frame(rec.frame_id) is None

    # 过期即停
    opened2 = stream.open_lease("full", ttl=5.0)
    rec2 = asyncio.run(stream.capture_frame(opened2["lease_id"]))
    assert rec2 is not None
    clock.wall += 6.0
    assert asyncio.run(stream.capture_frame(opened2["lease_id"])) is None
    assert len(calls) == n_calls + 1
    assert stream.resolve_authorized_frame(rec2.frame_id) is None


def test_static_heartbeat_and_change_event():
    clock = _Clock()
    frames = [{"ok": True, "image": {"data": _png((0, 0, 0)), "width": 8,
                                     "height": 8, "format": "png"}}]

    def capture(**kw):
        return frames[-1]

    stream = _stream(capture, clock, heartbeat_interval=5.0)
    lid = stream.open_lease("full")["lease_id"]
    first = asyncio.run(stream.capture_frame(lid))
    assert first.changed is True and first.heartbeat is False
    ev = stream.make_gate_event(first)
    assert ev and ev["frame_id"] == first.frame_id and ev["status"] == "CHANGE"
    assert ev["decision_id"] == first.decision_id

    # 静止未到心跳间隔：不产生新帧
    clock.mono += 1.0
    assert asyncio.run(stream.capture_frame(lid)) is None
    # 到心跳间隔：产生心跳帧但不产生唤醒事件
    clock.mono += 5.0
    hb = asyncio.run(stream.capture_frame(lid))
    assert hb is not None and hb.heartbeat is True and hb.changed is False
    assert stream.make_gate_event(hb) is None
    # 画面变化：计算差异与包围盒
    frames.append({"ok": True, "image": {"data": _png((200, 200, 200)), "width": 8,
                                        "height": 8, "format": "png"}})
    clock.mono += 1.0
    changed = asyncio.run(stream.capture_frame(lid))
    assert changed is not None and changed.changed and not changed.heartbeat
    assert changed.change_score > 0 and changed.change_bbox and changed.change_bbox["width"] > 0
    ev2 = stream.make_gate_event(changed)
    assert ev2 and ev2["frame_id"] == changed.frame_id
    assert ev2["semantic_fingerprint"] != ev["semantic_fingerprint"]


def test_change_gate_only_reevaluates_when_waiting_and_authorized():
    gate = ChangeGate()
    ev = {"check": "observe.change", "status": "CHANGE", "frame_id": "f1",
          "source": "screen", "scope": "full", "semantic_fingerprint": "fp1"}
    assert gate.consume(ev, waiting=False, authorized=True) is None
    assert gate.consume(ev, waiting=True, authorized=False) is None
    w1 = gate.consume(ev, waiting=True, authorized=True)
    assert w1["action"] == "reevaluate_subgoal" and "click" not in str(w1)
    # 同 fingerprint 合并去重；reset 后可再次唤醒
    assert gate.consume(ev, waiting=True, authorized=True) is None
    gate.reset()
    assert gate.consume(ev, waiting=True, authorized=True) is not None
    # 心跳/非 CHANGE 事件不唤醒
    assert gate.consume({"frame_id": "x", "heartbeat": True}, waiting=True,
                        authorized=True) is None
    assert gate.consume({"frame_id": "x", "status": "INFO"}, waiting=True,
                        authorized=True) is None


def test_task_context_gate_event_extended_and_backward_compatible():
    tc = TaskContext.create("t", "goal")
    old = {"check": "file_artifact", "ref": "x", "reason": "missing", "status": "FAIL",
           "ts": 1.0}
    tc.add_gate_event(**old)
    assert tc.gate_events == [old]
    tc.add_gate_event("observe.change", ref="f_1", reason="screen_changed",
                      status="CHANGE", ts=2.0, source="screen", scope="full",
                      trigger_reason="screen_changed", frame_id="f_1",
                      semantic_fingerprint="fp1", decision_id="d-1")
    loaded = TaskContext(tc.to_dict()).gate_events
    assert loaded[0] == old
    assert loaded[1]["frame_id"] == "f_1" and loaded[1]["decision_id"] == "d-1"
    assert loaded[1]["source"] == "screen" and loaded[1]["semantic_fingerprint"] == "fp1"


# ── API: /api/desktop/cua 裸帧收口 ──

class _FakeOS:
    def __init__(self, stream=None):
        self.frame_stream = stream
        self.calls = []

    async def cua_act(self, action, args, **kw):
        self.calls.append((action, args, kw))
        return {"ok": True, "routed": "standard"}


def test_cua_api_rejects_raw_frame_and_accepts_bound_frame(monkeypatch):
    clock = _Clock()

    def capture(**kw):
        return {"ok": True, "image": {"data": _png(), "width": 8, "height": 8,
                                      "format": "png"}}

    stream = _stream(capture, clock)
    lid = stream.open_lease("full")["lease_id"]
    rec = asyncio.run(stream.capture_frame(lid))
    fake = _FakeOS(stream)
    monkeypatch.setattr(_api, "os_instance", lambda: fake)

    # 裸 frame 明确拒绝，不调用 cua_act/model
    r = asyncio.run(desktop_cua_act(CuaActPayload(
        action="mouse:click", args={"x": 1, "y": 2}, frame="SECRETFRAME")))
    assert r["ok"] is False and r["denied"] is True and r["code"] == "frame_unbound"
    assert fake.calls == []

    # frame_id 缺失/错误/decision 不匹配均拒绝
    for payload in (
        CuaActPayload(action="mouse:click", args={}, frame_id="nope"),
        CuaActPayload(action="mouse:click", args={}, frame_id=rec.frame_id,
                      decision_id="wrong"),
    ):
        r = asyncio.run(desktop_cua_act(payload))
        assert r["denied"] is True and fake.calls == []

    # 有效 frame_id + decision_id：使用 FrameStore 内部帧，不经调用方原始输入
    r = asyncio.run(desktop_cua_act(CuaActPayload(
        action="mouse:click", args={"x": 1}, frame_id=rec.frame_id,
        decision_id=rec.decision_id, task="open")))
    assert fake.calls and fake.calls[0][2]["frame_b64"] == rec.image_b64
    assert fake.calls[0][2]["task_goal"] == "open"

    # 租约吊销后 frame_id 失效
    stream.revoke_lease(lid)
    r = asyncio.run(desktop_cua_act(CuaActPayload(
        action="mouse:click", args={}, frame_id=rec.frame_id)))
    assert r["denied"] is True and len(fake.calls) == 1


# ── BackendEngine 门控统一 ──

class _DummyBackend:
    meta = BackendMeta("local", "local", "local", True)


def test_backend_engine_active_requires_gate_probe():
    reg = BackendRegistry()
    assert BackendEngine(reg).active() is False
    reg.register(_DummyBackend())

    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return False

    eng = BackendEngine(reg, gate_probe=probe)
    assert eng.active() is False and calls["n"] == 1
    # 缓存 TTL 内不重复探测
    assert eng.active() is False and calls["n"] == 1
    assert eng.active(force=True) is False and calls["n"] == 2

    def boom():
        raise RuntimeError("probe down")

    assert BackendEngine(reg, gate_probe=boom).active(force=True) is False
    assert BackendEngine(reg, gate_probe=lambda: True).active(force=True) is True


def test_frame_store_bounded_and_drop_lease():
    store = FrameStore(max_frames=2)
    for i in range(3):
        store.put(_frame_record(f"f{i}", lease="L1" if i < 2 else "L2"))
    assert len(store) == 2 and store.public("f0") is None
    assert store.public("f1") is not None and store.public("f2") is not None
    assert store.drop_lease("L1") == 1
    assert store.public("f1") is None and store.public("f2") is not None


def _frame_record(frame_id, lease="L1"):
    from foxclaw.desktop.frame_stream import FrameRecord
    return FrameRecord(frame_id=frame_id, lease_id=lease, source="screen", scope="full",
                       decision_id="d", taint=3, captured_at=1.0, monotonic=1.0,
                       image_b64="img")
