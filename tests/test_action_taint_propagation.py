"""I3: 观察污点完整进入动作授权,由 PolicyGate 统一裁决。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from foxclaw.core.confirm_nonce import ConfirmationBroker
from foxclaw.core.injection_guard import TAINT_PERSONAL, TAINT_SENSITIVE
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.action import browser_act
from foxclaw.skills.desktop import desktop_act
from foxclaw.skills.permission import PermissionRules, evaluate as _perm_eval


class _RecordingGate:
    def __init__(self, decision="allow"):
        self.decision = decision
        self.calls = []

    def check_action(self, spec, args, rules=None, confirmed=False, **kwargs):
        self.calls.append({"spec": spec, "args": args, "confirmed": confirmed,
                           "taint_level": kwargs.get("taint_level", 0),
                           "taint_threshold": kwargs.get("taint_threshold", 0)})
        level = {"allow": "allow", "ask": "confirm", "deny": "deny"}[self.decision]
        return SimpleNamespace(level=level, reason="test", decision_id="d-1",
                               raw=SimpleNamespace(decision=self.decision, reason="test"))


async def _act(_action, _args):
    return {"ok": True}


async def _act_browser(_args):
    return {"ok": True}


def _desktop(gate, **kwargs):
    return asyncio.run(desktop_act(
        gate, _act, kwargs.pop("action", "mouse:click"), {},
        rules=PermissionRules(), confirms=ConfirmationBroker(), **kwargs))


def test_desktop_capability_passes_taint_to_policy_gate():
    gate = _RecordingGate()
    _desktop(gate, taint_level=TAINT_SENSITIVE, taint_threshold=TAINT_PERSONAL)
    assert gate.calls[0]["taint_level"] == TAINT_SENSITIVE
    assert gate.calls[0]["taint_threshold"] == TAINT_PERSONAL


def test_browser_capability_passes_taint_to_policy_gate():
    gate = _RecordingGate()
    asyncio.run(browser_act(gate, _act_browser, "extract", {"type": "extract"},
                            rules=PermissionRules(),
                            taint_level=TAINT_SENSITIVE,
                            taint_threshold=TAINT_PERSONAL))
    assert gate.calls[0]["taint_level"] == TAINT_SENSITIVE
    assert gate.calls[0]["taint_threshold"] == TAINT_PERSONAL


def test_desktop_tool_guard_does_not_duplicate_authorization():
    from foxclaw.agents.mixins.tool_exec import _guard_tool

    gate = _RecordingGate()
    agent = SimpleNamespace(_caps={"policy_gate": gate}, _think=lambda **k: None,
                            _taint_level=0)
    early, _ = _guard_tool(agent, "desktop_act",
                           {"action": "mouse:click", "args": {}})
    assert early is None
    assert gate.calls == []


def test_desktop_tool_path_uses_session_taint_not_model_supplied_args():
    """模型在 args 里塞 taint_level=0 不能清掉会话已有污点。"""
    from foxclaw.agents.mixins.tool_exec import _invoke_tool

    recorded = {}

    async def cap(action, args, **kwargs):
        recorded.update(kwargs)
        return {"ok": True}

    agent = SimpleNamespace(_caps={"desktop_act": cap}, _think=lambda **k: None,
                            _taint_level=TAINT_SENSITIVE)
    _invoke_tool(agent, "desktop_act",
                 {"action": "mouse:click", "args": {"taint_level": 0, "taint_threshold": 0}},
                 taint_sink=[], inherited_taint=0)
    assert recorded["taint_level"] == TAINT_SENSITIVE
    assert recorded["taint_threshold"] == TAINT_PERSONAL


def test_deny_is_not_bypassed_by_confirmation_and_taint():
    gate = PolicyGate(action_evaluator=_perm_eval)
    out = asyncio.run(desktop_act(
        gate, _act, "shell:run", {"command": "echo x"},
        rules=PermissionRules(deny=["desktop:shell:run"]), confirmed=True,
        confirms=ConfirmationBroker(), taint_level=TAINT_SENSITIVE,
        taint_threshold=TAINT_PERSONAL))
    assert out["denied"] is True and out["level"] == "deny"


def test_taint_raises_gate_only_for_side_effecting_actions():
    """污点只提高有副作用动作的门槛,读动作与普通操作不被一律阻断。"""
    gate = PolicyGate(action_evaluator=_perm_eval)
    write = _desktop(gate, action="mouse:click",
                     taint_level=TAINT_PERSONAL, taint_threshold=TAINT_PERSONAL)
    assert write["denied"] and write["level"] == "confirm" and write["confirm_nonce"]

    read = _desktop(gate, action="clipboard:read",
                    taint_level=TAINT_PERSONAL, taint_threshold=TAINT_PERSONAL)
    assert read["ok"] is True

    # 无污点时读动作同样放行:污点没有把所有桌面操作一刀切地变成需确认
    plain = _desktop(gate, action="clipboard:read", taint_level=0,
                     taint_threshold=TAINT_PERSONAL)
    assert plain["ok"] is True


def test_confirmed_action_with_nonce_is_not_blocked_by_taint():
    """用户在回路确认后,污点门槛不应重复阻断同一动作。"""
    gate = PolicyGate(action_evaluator=_perm_eval)
    broker = ConfirmationBroker()
    first = asyncio.run(desktop_act(gate, _act, "mouse:click", {},
                                    rules=PermissionRules(), confirms=broker,
                                    taint_level=TAINT_PERSONAL,
                                    taint_threshold=TAINT_PERSONAL))
    assert first["denied"] and first["confirm_nonce"]
    done = asyncio.run(desktop_act(
        gate, _act, "mouse:click", {}, rules=PermissionRules(), confirms=broker,
        confirmed=True, confirm_nonce=first["confirm_nonce"],
        taint_level=TAINT_PERSONAL, taint_threshold=TAINT_PERSONAL))
    assert done["ok"] is True


def test_inherited_taint_reaches_capability_on_worker_path():
    """worker 线程不继承 contextvar:主线程算好的污点必须显式透传。"""
    from foxclaw.agents.mixins.tool_exec import _invoke_tool

    recorded = {}

    async def cap(action, args, **kwargs):
        recorded.update(kwargs)
        return {"ok": True}

    agent = SimpleNamespace(_caps={"desktop_act": cap}, _think=lambda **k: None,
                            _taint_level=0)
    _invoke_tool(agent, "desktop_act", {"action": "mouse:click", "args": {}},
                 taint_sink=[], inherited_taint=TAINT_SENSITIVE)
    assert recorded["taint_level"] == TAINT_SENSITIVE
    assert recorded["taint_threshold"] == TAINT_PERSONAL
