""" 观察通道测试:ObservationIntent + ObservationRules + evaluate_observation +
PolicyGate.check_observation 分流。

验证(7 约束 / 5 验收的合成形态):
 - scope 限制:指定窗口授权不扩展到其他窗口
 - fail-closed:未声明感知源 / 未授权观察一律拒绝
 - deny 优先
 - 跨通道独立:操作 read 不自动放行屏幕;观察授权不当操作授权用
 - check_observation:评估器缺失 fail-closed;allow/deny 归一化为 Verdict + decision_id
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills import intent as intent_mod
from foxclaw.skills.intent import ObservationIntent
from foxclaw.skills.observation import (ObservationRules, evaluate_observation, observe,
                                       observe_allow_rules, screen_capture_request)
from foxclaw.skills.permission import PermissionRules, evaluate


def _skill(sid, side_effect="read"):
    return SimpleNamespace(id=sid, side_effect=side_effect, kind="tool",
                           destructive=False, external=False, read_only=None,
                           trust_level=None, params={})


def test_default_observe_allow_is_safe():
    rules = ObservationRules(allow=observe_allow_rules(None))
    for source in ("screen", "windows", "uia", "ocr"):
        obs = SimpleNamespace(source=source, scope="full")
        assert evaluate_observation(obs, rules).decision == "allow"
    for source in ("browser", "clipboard"):
        obs = SimpleNamespace(source=source, scope="full")
        assert evaluate_observation(obs, rules).decision == "deny"
    assert observe_allow_rules("") == list(observe_allow_rules(None))
    assert observe_allow_rules("none") == []


def test_screen_capture_request_scope():
    assert screen_capture_request() == ("full", {}, "")
    scope, kw, err = screen_capture_request({"x": "1", "y": 2, "width": 3, "height": 4})
    assert (scope, kw, err) == (
        "region:1:2:3:4",
        {"region": {"x": 1, "y": 2, "width": 3, "height": 4}}, "")
    assert screen_capture_request(target="12345") == (
        "window:12345", {"target": "12345"}, "")
    assert screen_capture_request({"x": 0, "y": 0, "width": 1, "height": 1}, "w")[2]
    assert screen_capture_request({"x": 0, "y": 0, "width": 0, "height": 1})[2]


def test_observe_passes_perceive_kwargs():
    seen = {}

    async def fake_perceive(**kw):
        seen.update(kw)
        return {"ok": True}

    gate = PolicyGate(observation_evaluator=evaluate_observation)
    r = asyncio.run(observe(
        gate, fake_perceive, "screen", "region:1:2:3:4",
        rules=ObservationRules(allow=["screen:region:*"]),
        perceive_kwargs={"region": {"x": 1, "y": 2, "width": 3, "height": 4}}))
    assert r.allowed and seen["region"]["width"] == 3


def test_scope_limit_window():
    rules = ObservationRules(allow=["screen:window:1234"])
    assert evaluate_observation(ObservationIntent("screen", "window:1234"), rules).decision == "allow"
    assert evaluate_observation(ObservationIntent("screen", "window:5678"), rules).decision == "deny"
    assert evaluate_observation(ObservationIntent("screen", "full"), rules).decision == "deny"


def test_unbound_source_fail_closed():
    assert evaluate_observation(ObservationIntent("unknown", "full")).decision == "deny"
    assert evaluate_observation(ObservationIntent("screen", "full")).decision == "deny"


def test_deny_overrides_allow():
    rules = ObservationRules(allow=["screen:*"], deny=["screen:full"])
    assert evaluate_observation(ObservationIntent("screen", "full"), rules).decision == "deny"
    assert evaluate_observation(ObservationIntent("screen", "window:1"), rules).decision == "allow"


def test_decision_carries_no_taint():
    # 污点不在此层判定:sensitivity 是 语义标签, 污点由 taint_level(source) 决定。
    d = evaluate_observation(ObservationIntent("browser", "page", sensitivity="sensitive"),
                             ObservationRules(allow=["browser:*"]))
    assert d.decision == "allow"
    assert not hasattr(d, "taint")


def test_channels_independent():
    # 操作 read 放行,不自动放行屏幕观察(验收 2/4)。
    assert evaluate(_skill("calculator", side_effect="read"), {},
                    rules=PermissionRules()).decision == "allow"
    assert evaluate_observation(ObservationIntent("screen", "full"),
                                ObservationRules()).decision == "deny"
    # 观察授权不当操作授权用(验收 1):观察 allow screen,操作 deny 仍拦点击。
    intent_mod.register("desktop_click", "input", "click", effect="write")
    assert evaluate(_skill("desktop_click", side_effect="write"), {},
                    rules=PermissionRules(deny=["input.click"])).decision == "deny"


def test_check_observation_fail_closed():
    gate = PolicyGate()  # 未注入观察评估器
    v = gate.check_observation(ObservationIntent("screen", "full"))
    assert v.allowed is False and v.level == "deny" and v.source == "observation"
    assert v.decision_id, v


def test_check_observation_normalizes():
    gate = PolicyGate(observation_evaluator=evaluate_observation)
    ok = gate.check_observation(ObservationIntent("screen", "window:1"),
                                rules=ObservationRules(allow=["screen:window:1"]))
    assert ok.allowed is True and ok.level == "allow" and ok.decision_id, ok
    bad = gate.check_observation(ObservationIntent("screen", "full"))
    assert bad.allowed is False and bad.level == "deny" and bad.decision_id, bad
