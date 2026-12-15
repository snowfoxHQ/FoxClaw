"""CUA 双轨桌面操控：模型缺失/失败回退标准链路，模型可用仍过同一安全边界。"""
import pytest

from foxclaw.desktop.cua import CuaConfig, CuaEngine, GateEvent, CuaProposal
from foxclaw.skills.cua_act import cua_act

pytestmark = pytest.mark.anyio


class FakeDesktopAct:
    def __init__(self):
        self.calls = []

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        if action == "mouse:click":
            return {"ok": True, "decision_id": "d-1", "execution_backend": "local"}
        return {"ok": True, "decision_id": "d-2", "execution_backend": "local"}


class FakeEngine:
    def __init__(self, active=True, proposal=None, boom=False):
        self._active = active
        self._proposal = proposal
        self._boom = boom

    def active(self):
        if self._boom:
            raise RuntimeError("active boom")
        return self._active

    def propose(self, frame, task, history):
        if self._boom:
            raise RuntimeError("propose boom")
        return self._proposal


async def test_no_engine_goes_standard():
    act = FakeDesktopAct()
    out = await cua_act(act, None, "mouse:click", {"x": 1, "y": 2})
    assert out["routed"] == "standard"
    assert act.calls == [("mouse:click", {"x": 1, "y": 2}, {})]


async def test_engine_inactive_goes_standard():
    act = FakeDesktopAct()
    eng = FakeEngine(active=False)
    out = await cua_act(act, eng, "mouse:click", {"x": 1, "y": 2})
    assert out["routed"] == "standard" and out["cua_active"] is False
    assert act.calls == [("mouse:click", {"x": 1, "y": 2}, {})]


async def test_engine_boom_goes_standard():
    act = FakeDesktopAct()
    out = await cua_act(act, FakeEngine(boom=True), "window:focus", {"target": "x"})
    assert out["routed"] == "standard"
    assert act.calls[0][0] == "window:focus"


async def test_wait_or_empty_proposal_goes_standard():
    act = FakeDesktopAct()
    for proposal in (CuaProposal(approved=False, reason="gate WAIT"),
                     CuaProposal(approved=True, actions=[])):
        act.calls.clear()
        out = await cua_act(act, FakeEngine(proposal=proposal), "mouse:click", {"x": 9})
        assert out["routed"] == "standard"
        assert act.calls == [("mouse:click", {"x": 9}, {})]


async def test_approved_proposal_routes_cua_and_uses_same_boundary():
    act = FakeDesktopAct()
    proposal = CuaProposal(actions=[("mouse:click", {"x": 5, "y": 6}),
                                    ("keyboard:type", {"text": "hi"})],
                           approved=True, source="cua")
    out = await cua_act(act, FakeEngine(proposal=proposal), "mouse:click", {"x": 1},
                        confirmed=True, confirm_nonce="n1", session="s1")
    assert out["routed"] == "cua" and out["ok"] is True
    assert [c[0] for c in act.calls] == ["mouse:click", "keyboard:type"]
    # 确认语义原样透传到每一条候选动作的安全边界
    assert all(c[2]["confirm_nonce"] == "n1" and c[2]["session"] == "s1"
               for c in act.calls)


async def test_denied_candidate_stops_without_fallback_replay():
    class DenyAct(FakeDesktopAct):
        async def __call__(self, action, args, **kwargs):
            self.calls.append((action, args, kwargs))
            if action == "mouse:click":
                return {"ok": False, "denied": True, "level": "deny", "reason": "blocked"}
            return {"ok": True}

    act = DenyAct()
    proposal = CuaProposal(actions=[("mouse:click", {"x": 5}),
                                    ("keyboard:type", {"text": "hi"})], approved=True)
    out = await cua_act(act, FakeEngine(proposal=proposal), "window:focus", {"target": "x"})
    assert out["routed"] == "cua" and out["ok"] is False
    assert [c[0] for c in act.calls] == ["mouse:click"]  # 未换动作重跑、未回退


# ── 引擎自身：配置缺失零请求，协议异常一律 WAIT ──

def test_no_config_never_active():
    eng = CuaEngine(CuaConfig())
    assert eng.config.configured is False
    assert eng.active(force=True) is False
    assert eng.gate("x").decision == "WAIT"


def test_probe_and_gate_protocol(monkeypatch):
    calls = []

    def opener(url, payload, token, timeout):
        calls.append((url, payload.get("mode")))
        if payload.get("mode") == "probe":
            return {"decision": "WAIT"}
        return {"decision": "ANSWER", "reason": "form-ready", "frame_ref": "f1"}

    cfg = CuaConfig(gate_url="http://g", cua_url="http://c", cua_model="m")
    eng = CuaEngine(cfg, opener=opener)
    assert eng.active(force=True) is True
    ev = eng.gate("frame")
    assert ev.decision == "ANSWER" and ev.reason == "form-ready"
    assert [c[1] for c in calls] == ["probe", "gate"]


def test_propose_filters_non_visual_and_bad_actions():
    def opener(url, payload, token, timeout):
        if payload.get("mode") == "gate":
            return {"decision": "ANSWER", "reason": "r"}
        return {"actions": [
            {"action": "shell:run", "args": {"command": "x"}},   # 非视觉，过滤
            {"action": "mouse:click", "args": "bad"},             # args 非 dict，过滤
            {"action": "keyboard:type", "args": {"text": "ok"}},
        ]}

    cfg = CuaConfig(gate_url="http://g", cua_url="http://c", cua_model="m")
    eng = CuaEngine(cfg, opener=opener)
    p = eng.propose("f", "goal")
    assert p.approved is True
    assert p.actions == [("keyboard:type", {"text": "ok"})]


def test_env_config_from_env(monkeypatch):
    monkeypatch.setenv("FOXCLAW_CUA_GATE_URL", "http://g")
    monkeypatch.setenv("FOXCLAW_CUA_MODEL_URL", "http://c")
    monkeypatch.setenv("FOXCLAW_CUA_MODEL", "m")
    cfg = CuaConfig.from_env()
    assert cfg.configured is True
    assert (cfg.gate_url, cfg.cua_url, cfg.cua_model) == ("http://g", "http://c", "m")
