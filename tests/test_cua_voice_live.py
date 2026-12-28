"""Phase 4: 可选语音管线（push-to-talk/partial/本地 STT）与 Live 预览边界。"""
import json
import urllib.request

import pytest

from foxclaw.core.task_context import STATUS_IN_PROGRESS, TaskContext
from foxclaw.desktop.cua_decider import CuaDecider
from foxclaw.desktop.cua_live import (
    CuaLiveSession, LiveConfig, QwenRealtimeTransport, build_qwen_realtime_transport,
)
from foxclaw.desktop.cua_voice import (LocalSTTClient, VoiceConfig, VoicePipeline,
                                      live_allowed_with_local_stt)

pytestmark = pytest.mark.anyio


# ── 语音配置与本地 STT ──

def test_voice_config_defaults_and_loopback_only(monkeypatch):
    for k in ("FOXCLAW_VOICE_ENABLED", "FOXCLAW_STT_URL", "FOXCLAW_STT_MODEL"):
        monkeypatch.delenv(k, raising=False)
    cfg = VoiceConfig.from_env()
    assert cfg.enabled is False and cfg.local_stt_enabled is False
    assert VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt",
                       stt_model="whisper").local_stt_enabled is True
    assert VoiceConfig(enabled=True, stt_url="http://localhost:9000/stt",
                       stt_model="whisper").local_stt_enabled is True
    assert VoiceConfig(enabled=True, stt_url="http://[::1]:9000/stt",
                       stt_model="whisper").local_stt_enabled is True
    assert VoiceConfig(enabled=True, stt_url="https://api.example.com/stt",
                       stt_model="whisper").local_stt_enabled is False
    assert VoiceConfig(enabled=True, stt_url="file:///tmp/stt",
                       stt_model="whisper").local_stt_enabled is False
    assert VoiceConfig(enabled=False, stt_url="http://127.0.0.1:9000/stt",
                       stt_model="whisper").local_stt_enabled is False


def test_local_stt_inactive_zero_transport_and_invalid_audio():
    calls = []
    cfg = VoiceConfig(enabled=False, stt_url="http://127.0.0.1:9000/stt", stt_model="w")
    client = LocalSTTClient(cfg, transport=lambda b: calls.append(b) or {"text": "hi"})
    assert client.active() is False
    r = client.transcribe(b"audio")
    assert r["ok"] is False and r["reason"] == "stt_inactive" and calls == []

    # 非回环端点拒绝（即使 enabled）
    cloud = LocalSTTClient(VoiceConfig(enabled=True, stt_url="https://api.example.com/stt",
                                       stt_model="w"),
                           transport=lambda b: calls.append(b) or {"text": "hi"})
    assert cloud.transcribe(b"audio")["ok"] is False and calls == []

    local = LocalSTTClient(VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt",
                                       stt_model="w"),
                           transport=lambda b: {"text": "  打开记事本。 "})
    assert local.active() is True
    assert local.transcribe(b"audio") == {"ok": True, "text": "打开记事本。"}
    assert local.transcribe(b"")["ok"] is False
    empty = LocalSTTClient(VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt",
                                       stt_model="w"),
                           transport=lambda b: {"text": ""})
    assert empty.transcribe(b"a")["ok"] is False


def test_local_stt_disables_proxy_and_rejects_redirects(monkeypatch):
    cfg = VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt", stt_model="w")
    client = LocalSTTClient(cfg)
    captured = {}
    real_build = urllib.request.build_opener

    def spy(*handlers):
        captured["handlers"] = handlers
        return real_build(*handlers)

    monkeypatch.setattr(urllib.request, "build_opener", spy)
    opener = client._opener()
    assert opener is not None
    proxies = [h for h in captured["handlers"]
               if isinstance(h, urllib.request.ProxyHandler)]
    assert proxies and proxies[0].proxies == {}
    redirects = [h for h in captured["handlers"] if type(h).__name__ == "_NoRedirect"]
    assert redirects
    assert redirects[0].redirect_request(None, None, 302, "", {}, "http://evil") is None


# ── VoicePipeline: push-to-talk + partial 判定 ──

class _DictDecider(CuaDecider):
    def __init__(self, answers):
        self.answers = answers

    def ask(self, question, payload=None):
        a = self.answers.get(question, "unknown")
        return {"question": question, "answer": a, "reason": "test",
                "source": "test", "fail_closed": False}


def test_voice_disabled_zero_mic_access():
    started, stopped = [], []
    p = VoicePipeline(VoiceConfig(enabled=False), decider=CuaDecider(),
                      mic_start=lambda: started.append(1),
                      mic_stop=lambda: stopped.append(1))
    r = p.start_push_to_talk()
    assert r["ok"] is False and r["status"] == "disabled"
    assert started == [] and stopped == [] and p.active is False
    r = p.finish_push_to_talk(b"audio", task="t")
    assert r["ok"] is False and r["status"] == "disabled" and r["execute"] is False
    assert started == [] and stopped == []


def test_voice_partial_requires_addressed_and_complete():
    p = VoicePipeline(VoiceConfig(enabled=True), mic_start=lambda: None,
                      mic_stop=lambda: None)
    # 不确定/未完整/不是对任务说 → 一律不执行
    cases = [
        (_DictDecider({"addressed": "uncertain", "complete": "ready"}), "随便", False),
        (_DictDecider({"addressed": "no", "complete": "ready"}), "天气", False),
        (_DictDecider({"addressed": "yes", "complete": "wait"}), "打开记", False),
        (_DictDecider({"addressed": "yes", "complete": "ready"}), "打开记事本。", True),
    ]
    for decider, text, should in cases:
        p.decider = decider
        r = p.evaluate_partial(text, task="打开记事本")
        assert r["execute"] is should, (text, r)
        if not should:
            assert r["action"] == "wait"
    assert p.evaluate_partial("", task="t")["execute"] is False

    # 真实本地启发式：partial 不完整不执行，完整且相关才执行
    p.decider = CuaDecider()
    assert p.evaluate_partial("打开", task="打开记事本")["execute"] is False
    assert p.evaluate_partial("打开记事本。", task="打开记事本")["execute"] is True


def test_voice_push_to_talk_stt_failure_and_success():
    started, stopped = [], []
    cfg = VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt", stt_model="w")
    stt = LocalSTTClient(cfg, transport=lambda audio: {"text": "打开记事本。"})
    p = VoicePipeline(cfg, decider=_DictDecider({"addressed": "yes", "complete": "ready"}),
                      mic_start=lambda: started.append(1),
                      mic_stop=lambda: stopped.append(1), stt_client=stt)
    assert p.start_push_to_talk()["ok"] is True and started == [1]
    r = p.finish_push_to_talk(b"audio", task="打开记事本")
    assert stopped == [1] and p.active is False
    assert r["ok"] is True and r["status"] == "evaluated" and r["execute"] is True
    assert r["transcript"] == "打开记事本。"

    # partial 尚未 ready → 不执行
    p.decider = _DictDecider({"addressed": "yes", "complete": "wait"})
    r = p.finish_push_to_talk(b"audio", task="打开记事本")
    assert r["execute"] is False and r["status"] == "evaluated"

    # STT 失败 / 无音频 → 不执行
    bad = VoicePipeline(cfg, decider=CuaDecider(),
                        stt_client=LocalSTTClient(cfg, transport=lambda a: {"text": ""}))
    r = bad.finish_push_to_talk(b"audio", task="t")
    assert r["ok"] is False and r["status"] == "stt_failed" and r["execute"] is False
    r = bad.finish_push_to_talk(None, task="t")
    assert r["ok"] is False and r["status"] == "no_audio" and r["execute"] is False


# ── Live 预览 ──

class _Boundary:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        if action in self.responses:
            r = self.responses[action]
            return r(action, args, kwargs) if callable(r) else r
        return {"ok": True, "decision_id": "d"}


def _fake_live_transport(events, calls):
    def transport(prompt):
        calls.append(prompt)
        return list(events)
    return transport


def test_live_config_default_off_and_cloud_opt_in():
    assert LiveConfig().configured is False
    assert CuaLiveSession().active() is False
    local = LiveConfig(enabled=True, url="http://127.0.0.1:9000/live", model="m")
    assert local.configured is True
    cloud = LiveConfig(enabled=True, url="https://api.example.com/live", model="m")
    assert cloud.configured is False
    assert CuaLiveSession(cloud, transport=lambda p: []).active() is False
    cloud_ok = LiveConfig(enabled=True, url="https://api.example.com/live", model="m",
                          allow_cloud=True)
    assert cloud_ok.configured is True
    assert CuaLiveSession(cloud_ok, transport=lambda p: []).active() is True


async def test_live_inactive_zero_network():
    calls = []
    transport = _fake_live_transport([{"type": "text", "text": "hi"}], calls)
    session = CuaLiveSession(LiveConfig(enabled=False), transport=transport)
    out = await session.run(_Boundary(), prompt="t")
    assert out["ok"] is False and out["status"] == "live_inactive"
    assert calls == [] and list(session.stream_events(prompt="t")) == []
    out = await session.apply_tool_call(_Boundary(), {"type": "tool_call",
                                                      "action": "mouse:click",
                                                      "args": {"x": 1, "y": 2}})
    assert out["status"] == "live_inactive"


async def test_live_tool_calls_use_same_boundary_mode_and_confirm():
    events = [
        {"type": "text", "text": "我要点击"},
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 1, "y": 2}},
        {"type": "done"},
        {"type": "tool_call", "action": "keyboard:type", "args": {"text": "late"}},
    ]
    calls = []
    transport = _fake_live_transport(events, calls)
    cfg = LiveConfig(enabled=True, url="http://127.0.0.1:9000/live", model="m")
    session = CuaLiveSession(cfg, transport=transport)
    tc = TaskContext.create("t", "goal")
    boundary = _Boundary()
    out = await session.run(boundary, prompt="do", mode="drive", task_context=tc,
                            confirmed=True, confirm_nonce="caller")
    assert out["status"] == "done_candidate" and out["candidate_terminal"] == "done"
    assert out["ok"] is True
    assert boundary.calls and boundary.calls[0][0] == "mouse:click"
    assert boundary.calls[0][2]["confirmed"] is False
    assert boundary.calls[0][2]["confirm_nonce"] == ""
    assert boundary.calls[0][2]["mode"] == "drive"
    assert len(boundary.calls) == 1  # done 后不再执行
    assert out["texts"] == ["我要点击"]
    assert tc.candidate_terminal == "done" and tc.status == STATUS_IN_PROGRESS


async def test_live_default_mode_is_dry_run_and_confirmation_pauses():
    calls = []
    transport = _fake_live_transport([
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 1, "y": 2}},
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 3, "y": 4}},
    ], calls)
    cfg = LiveConfig(enabled=True, url="http://127.0.0.1:9000/live", model="m")
    session = CuaLiveSession(cfg, transport=transport)
    boundary = _Boundary()
    out = await session.run(boundary, prompt="t")
    assert boundary.calls[0][2]["mode"] == "dry_run"
    assert out["status"] == "completed" and len(boundary.calls) == 2

    # 确认暂停 + 后续工具调用不执行
    boundary2 = _Boundary({"mouse:click": lambda a, ar, kw: {
        "ok": False, "denied": True, "level": "confirm", "confirm_nonce": "n1",
        "decision_id": "d1"}})
    session2 = CuaLiveSession(cfg, transport=lambda p: iter([
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 1, "y": 2}},
        {"type": "tool_call", "action": "keyboard:type", "args": {"text": "late"}},
    ]))
    out = await session2.run(boundary2, prompt="t", mode="drive")
    assert out["status"] == "confirm_required" and out["ok"] is False
    assert out["pending_actions"][0]["confirm_nonce"] == "n1"
    assert len(boundary2.calls) == 1

    # 拒绝停止，不重试、不执行后续
    boundary3 = _Boundary({"mouse:click": {"ok": False, "denied": True,
                                           "level": "deny", "reason": "blocked"}})
    out = await session2.run(boundary3, prompt="t", mode="drive")
    assert out["status"] == "blocked" and len(boundary3.calls) == 1


def test_local_stt_disables_live_mode():
    voice = VoiceConfig(enabled=True, stt_url="http://127.0.0.1:9000/stt", stt_model="w")
    assert live_allowed_with_local_stt(voice) is False
    assert live_allowed_with_local_stt(VoiceConfig()) is True
    cfg = LiveConfig(enabled=True, url="http://127.0.0.1:9000/live", model="m")
    calls = []
    session = CuaLiveSession(cfg, transport=_fake_live_transport(
        [{"type": "text", "text": "hi"}], calls), voice_config=voice)
    assert session.active() is False
    assert list(session.stream_events(prompt="t")) == [] and calls == []
    paused = CuaLiveSession(cfg, transport=_fake_live_transport([], calls),
                            voice_config=VoiceConfig(enabled=False))
    assert paused.active() is True


async def test_live_validator_and_cancel_and_bad_events():
    from foxclaw.desktop.cua_locate import ElementValidator

    validator = ElementValidator(tree_fn=lambda target="": None, tolerance=10)
    calls = []
    transport = _fake_live_transport([
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 10, "y": 10}},
    ], calls)
    cfg = LiveConfig(enabled=True, url="http://127.0.0.1:8000/live", model="m")
    session = CuaLiveSession(cfg, transport=transport)
    b = _Boundary()
    out = await session.apply_tool_call(b, {
        "type": "tool_call", "action": "mouse:click", "args": {"x": 10, "y": 10}},
        mode="drive", validator=validator)
    assert out["status"] == "validation_failed" and b.calls == []

    invalid = await session.apply_tool_call(b, {"type": "text", "text": "x"})
    assert invalid["status"] == "invalid_event"

    # 取消检查在读取事件时生效：明确取消时不执行工具调用
    state = {"cancel": True}
    b2 = _Boundary()
    out = await session.run(b2, prompt="t", mode="drive",
                            cancel_check=lambda: state["cancel"])
    assert out["status"] in ("completed", "cancelled") and b2.calls == []
    out = await CuaLiveSession(cfg, transport=lambda p: iter([
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 1, "y": 2}}])
    ).run(b2, prompt="t", mode="drive", cancel_check=lambda: True)
    assert out["status"] == "completed" and b2.calls == []


class _FakeWS:
    def __init__(self, events):
        self.events = list(events)
        self.sent = []
        self.closed = False

    def recv(self, timeout=None):
        if not self.events:
            raise TimeoutError("empty")
        ev = self.events.pop(0)
        return json.dumps(ev) if isinstance(ev, dict) else ev

    def send(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        self.closed = True


def test_qwen_realtime_transport_protocol_and_config():
    cfg = LiveConfig(enabled=True, url="wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
                     model="qwen3.8-omni-flash-realtime", token="sk-test",
                     allow_cloud=True, timeout=5)
    assert cfg.configured is True
    assert build_qwen_realtime_transport(cfg) is not None
    assert build_qwen_realtime_transport(LiveConfig(
        enabled=True, url="https://api.example.com/live", model="m",
        allow_cloud=True, token="sk")) is None

    ws = _FakeWS([
        {"type": "session.created"},
        {"type": "session.updated"},
        {"type": "response.output_item.added"},
        {"type": "response.text.delta", "delta": "好的 "},
        {"type": "response.function_call_arguments.done", "name": "desktop_act",
         "arguments": json.dumps({"action": "mouse:click", "args": {"x": 1, "y": 2}})},
        {"type": "response.text.delta", "delta": "已准备"},
        {"type": "response.done"},
    ])
    seen = {}

    def factory(url, headers):
        seen.update({"url": url, "headers": headers})
        return ws

    transport = QwenRealtimeTransport(cfg, api_key="sk-test", ws_factory=factory)
    events = transport("点击按钮")
    assert events == [
        {"type": "text", "text": "好的 "},
        {"type": "tool_call", "action": "mouse:click", "args": {"x": 1, "y": 2}},
        {"type": "text", "text": "已准备"},
    ]
    assert "model=qwen3.8-omni-flash-realtime" in seen["url"]
    assert seen["headers"]["Authorization"] == "Bearer sk-test"
    assert [m["type"] for m in ws.sent] == [
        "session.update", "conversation.item.create", "response.create"]
    session_cfg = ws.sent[0]["session"]
    assert session_cfg["modalities"] == ["text"]
    assert session_cfg["tools"][0]["name"] == "desktop_act"
    assert ws.sent[1]["item"]["content"][0]["text"] == "点击按钮"
    assert ws.closed is True

    # 缺 Key / 连接异常均 fail-closed 返回空事件
    assert QwenRealtimeTransport(cfg, api_key="", ws_factory=factory)("x") == []

    def broken_factory(url, headers):
        raise RuntimeError("down")

    assert QwenRealtimeTransport(cfg, api_key="sk-test", ws_factory=broken_factory)("x") == []


async def test_live_session_auto_builds_qwen_transport_and_api_route(monkeypatch):
    cfg = LiveConfig(enabled=True, url="wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
                     model="qwen3.8-omni-flash-realtime", token="sk-test",
                     allow_cloud=True)
    assert CuaLiveSession(cfg).active() is True

    import foxclaw.api as _api
    from foxclaw.api.routes import desktop as route

    calls = []

    class _Live:
        def active(self):
            return True

        async def run(self, desktop_act, *, prompt="", mode="", session=""):
            calls.append((prompt, mode, session))
            return {"ok": True, "status": "completed"}

    os_obj = type("OS", (), {"desktop_act": object(), "cua_live": _Live()})()
    monkeypatch.setattr(_api, "os_instance", lambda: os_obj)
    out = await route.desktop_cua_live(route.CuaLivePayload(prompt="打开", session="s1"))
    assert out["ok"] is True and calls == [("打开", "dry_run", "s1")]

    os_obj.cua_live = None
    out2 = await route.desktop_cua_live(route.CuaLivePayload(prompt="x"))
    assert out2["code"] == "live_unavailable"
