"""CUA 双轨桌面操控：模型缺失/失败回退标准链路，有模型走两阶段确认闭环。"""
import pytest

from foxclaw.desktop.cua import CuaConfig, CuaEngine, CuaProposal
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


async def test_phase1_requests_confirm_without_executing():
    """阶段一：写动作候选拿 nonce 并返回 confirm_required，确认状态被剥离。"""
    class ConfirmAct(FakeDesktopAct):
        async def __call__(self, action, args, **kwargs):
            self.calls.append((action, args, kwargs))
            return {"ok": False, "level": "confirm", "confirm_nonce": "cand-nonce",
                    "decision_id": "d-c"}

    act = ConfirmAct()
    proposal = CuaProposal(actions=[("mouse:click", {"x": 5, "y": 6})],
                           approved=True, source="cua")
    out = await cua_act(act, FakeEngine(proposal=proposal), "window:focus", {"target": "x"},
                        confirmed=True, confirm_nonce="fallback-nonce")
    assert out["routed"] == "cua" and out["status"] == "confirm_required"
    assert out["pending_actions"][0]["confirm_nonce"] == "cand-nonce"
    # 阶段一强制 confirmed=False / 空 nonce（剥离 fallback 的确认状态）
    assert act.calls and act.calls[0][0] == "mouse:click"
    assert act.calls[0][2]["confirmed"] is False
    assert act.calls[0][2]["confirm_nonce"] == ""


async def test_force_hitl_proposal_sets_require_confirm():
    act = FakeDesktopAct()
    proposal = CuaProposal(actions=[("mouse:click", {"x": 5, "y": 6})],
                           approved=True, source="qwen-cua", force_hitl=True)
    out = await cua_act(act, FakeEngine(proposal=proposal), "window:focus", {})
    assert out["status"] == "executed"
    assert act.calls and act.calls[0][2]["require_confirm"] is True
    assert act.calls[0][2]["confirmed"] is False


async def test_dry_run_result_is_not_reported_as_executed():
    class DryAct(FakeDesktopAct):
        async def __call__(self, action, args, **kwargs):
            self.calls.append((action, args, kwargs))
            return {"ok": True, "dry_run": True, "executed": False,
                    "would_execute": False, "requires_confirmation": True}

    act = DryAct()
    proposal = CuaProposal(actions=[("mouse:click", {"x": 1})], approved=True)
    out = await cua_act(act, FakeEngine(proposal=proposal), "window:focus", {},
                        mode="dry_run")
    assert out["status"] == "dry_run" and out["ok"] is True
    out2 = await cua_act(
        act, FakeEngine(), "window:focus", {}, confirmed=True,
        pending_actions=[{"action": "mouse:click", "args": {"x": 1},
                          "confirm_nonce": "n1"}], mode="dry_run")
    assert out2["status"] == "dry_run" and out2["ok"] is True


async def test_phase2_replays_each_action_with_own_nonce():
    """阶段二：每条候选用自身 nonce 重放，跳过 propose（不再请求引擎）。"""
    class CountingEngine(FakeEngine):
        def __init__(self, proposal):
            super().__init__(proposal=proposal)
            self.propose_calls = 0

        def propose(self, frame, task, history):
            self.propose_calls += 1
            return super().propose(frame, task, history)

    act = FakeDesktopAct()
    eng = CountingEngine(CuaProposal(actions=[("mouse:click", {"x": 5})], approved=True))
    pending = [{"action": "mouse:click", "args": {"x": 5}, "confirm_nonce": "own-nonce"}]
    out = await cua_act(act, eng, "window:focus", {"target": "x"},
                        confirmed=True, pending_actions=pending, session="s1")
    assert out["routed"] == "cua" and out["status"] == "executed" and out["ok"] is True
    assert eng.propose_calls == 0  # 阶段二不重新 propose
    assert act.calls[0][0] == "mouse:click"
    assert act.calls[0][2]["confirm_nonce"] == "own-nonce"  # 用候选自身 nonce，非 fallback
    assert act.calls[0][2]["session"] == "s1"


async def test_phase2_stops_on_denied_without_replay():
    class DenyAct(FakeDesktopAct):
        async def __call__(self, action, args, **kwargs):
            self.calls.append((action, args, kwargs))
            return {"ok": False, "denied": True, "level": "deny", "reason": "blocked"}

    act = DenyAct()
    pending = [{"action": "mouse:click", "args": {"x": 5}, "confirm_nonce": "n"},
               {"action": "keyboard:type", "args": {"text": "hi"}, "confirm_nonce": "n2"}]
    out = await cua_act(act, FakeEngine(), "window:focus", {}, pending_actions=pending)
    assert out["routed"] == "cua" and out["ok"] is False
    assert [c[0] for c in act.calls] == ["mouse:click"]  # 未换动作重跑、未续跑第二条


# ── 真实组件端到端：确认绑定候选动作，链路真正可执行 ──

@pytest.fixture
def real_boundary():
    """用真实 PolicyGate + ConfirmationBroker + desktop_act 装配安全边界。"""
    from foxclaw.kernel.policy_gate import PolicyGate
    from foxclaw.core.confirm_nonce import ConfirmationBroker
    from foxclaw.skills.permission import evaluate as perm_evaluate
    from foxclaw.skills.desktop import desktop_act as real_desktop_act

    gate = PolicyGate(action_evaluator=perm_evaluate)
    broker = ConfirmationBroker()
    executed = []

    async def act(action, args):
        executed.append((action, args))
        return {"ok": True}

    async def boundary(action, args, **kwargs):
        return await real_desktop_act(gate, act, action, args,
                                      confirms=broker, **kwargs)

    return boundary, executed


async def test_real_two_phase_confirm_executes_candidate(real_boundary):
    """真实例证：用户确认候选动作后，该候选在真实安全边界下真正执行。"""
    boundary, executed = real_boundary
    proposal = CuaProposal(actions=[("mouse:click", {"x": 5, "y": 6})],
                           approved=True, source="cua")
    eng = FakeEngine(proposal=proposal)

    # 阶段一：得到绑定候选动作 mouse:click 的 nonce，未执行
    p1 = await cua_act(boundary, eng, "window:focus", {"target": "x"}, session="s1")
    assert p1["status"] == "confirm_required" and executed == []
    pending = p1["pending_actions"]
    assert pending[0]["action"] == "mouse:click" and pending[0]["confirm_nonce"]

    # 阶段二：用该 nonce 重放 → 真实边界 consume 通过 → 执行
    p2 = await cua_act(boundary, eng, "window:focus", {"target": "x"},
                       confirmed=True, session="s1", pending_actions=pending)
    assert p2["routed"] == "cua" and p2["ok"] is True
    assert executed == [("mouse:click", {"x": 5, "y": 6})]


async def test_real_force_hitl_blocks_allow_rule_bypass():
    """高危路由强制 HITL：即使 allow 规则放行，候选动作也必须先拿 nonce。"""
    from foxclaw.kernel.policy_gate import PolicyGate
    from foxclaw.core.confirm_nonce import ConfirmationBroker
    from foxclaw.skills.permission import PermissionRules, evaluate as perm_evaluate
    from foxclaw.skills.desktop import desktop_act as real_desktop_act

    gate = PolicyGate(action_evaluator=perm_evaluate)
    broker = ConfirmationBroker()
    executed = []

    async def act(action, args):
        executed.append((action, args))
        return {"ok": True}

    async def boundary(action, args, **kwargs):
        return await real_desktop_act(
            gate, act, action, args,
            rules=PermissionRules(allow=["desktop:mouse:click"]),
            confirms=broker, **kwargs)

    proposal = CuaProposal(actions=[("mouse:click", {"x": 5, "y": 6})],
                           approved=True, source="qwen-cua", force_hitl=True)
    out = await cua_act(boundary, FakeEngine(proposal=proposal),
                        "window:focus", {}, session="s2")
    assert out["status"] == "confirm_required" and executed == []
    assert out["pending_actions"][0]["confirm_nonce"]


async def test_real_wrong_nonce_does_not_execute(real_boundary):
    """真实例证：候选 nonce 不匹配时，写动作不执行（fail-closed）。"""
    boundary, executed = real_boundary
    pending = [{"action": "mouse:click", "args": {"x": 5}, "confirm_nonce": "bogus"}]
    out = await cua_act(boundary, FakeEngine(), "window:focus", {},
                        confirmed=True, session="s1", pending_actions=pending)
    assert out["ok"] is False and executed == []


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


def test_old_cua_engine_masks_audits_and_fails_closed():
    import base64
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 10, 10)).save(buf, format="PNG")
    frame_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    sent = []

    def opener(url, payload, token, timeout):
        sent.append((url, payload))
        if payload.get("mode") == "gate":
            return {"decision": "ANSWER", "reason": "r"}
        return {"actions": [{"action": "mouse:click", "args": {"x": 1, "y": 2}}]}

    class Auditor:
        def __init__(self):
            self.records = []

        def record(self, **kw):
            self.records.append(kw)
            return "d1"

    cfg = CuaConfig(gate_url="http://g", cua_url="http://c", cua_model="m")
    aud = Auditor()
    eng = CuaEngine(cfg, opener=opener,
                    sensitive_regions=[{"x": 0, "y": 0, "width": 4, "height": 4}],
                    auditor=aud)
    p = eng.propose(frame_b64, "任务")
    assert p.approved is True and p.actions == [("mouse:click", {"x": 1, "y": 2})]
    frames = [payload.get("frame") for url, payload in sent
              if payload.get("frame")]
    assert frames and all(f != frame_b64 for f in frames)
    img = Image.open(io.BytesIO(base64.b64decode(frames[-1]))).convert("RGB")
    assert img.getpixel((1, 1)) == (0, 0, 0)
    assert len(aud.records) == 1 and aud.records[0]["action"] == "cua_api_call"

    # 有效区域但截图无法解码 → fail-closed 不外发
    bad = CuaEngine(cfg, opener=opener,
                    sensitive_regions=[{"x": 0, "y": 0, "width": 4, "height": 4}])
    assert bad.propose("not-a-png", "任务").approved is False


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
