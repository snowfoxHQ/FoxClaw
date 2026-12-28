"""阶段4：CUA 命令白名单（只收窄、不放宽；禁用即停不替换）。"""
import pytest

from foxclaw.desktop.cua_command_policy import (DEFAULT_CUA_COMMANDS,
                                                cua_command_allow_rules,
                                                filter_commands, instant_allowed)
from foxclaw.desktop.cua_commands import parse_command_line
from foxclaw.desktop.cua_runtime import CuaRuntime, parse_command_lines
from foxclaw.desktop.frame_stream import FrameStream
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.observation import ObservationRules, evaluate_observation

pytestmark = pytest.mark.anyio


class _Boundary:
    def __init__(self):
        self.calls = []

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        return {"ok": True}


class _NoopMonitor:
    """测试用：不监听真实键鼠，避免并行/人工操作触发接管造成偶发失败。"""
    def __init__(self, mode="drive"):
        self.mode = mode

    def start(self):
        return None

    def stop(self):
        return None

    def is_running(self):
        return False

    def agent_input(self):
        from contextlib import nullcontext
        return nullcontext()


def _runtime(boundary, allowed):
    stream = FrameStream(
        PolicyGate(observation_evaluator=evaluate_observation),
        lambda **kw: {"ok": False},
        rules=ObservationRules(allow=["screen:*"]))
    return CuaRuntime(desktop_act=boundary, frame_stream=stream,
                      monitor_factory=lambda d, c, mode="drive": _NoopMonitor(mode),
                      allowed_commands=allowed)


def test_allow_rules_only_narrow_and_ignore_unknown(monkeypatch):
    assert cua_command_allow_rules("") == list(DEFAULT_CUA_COMMANDS)
    assert cua_command_allow_rules("none") == []
    assert cua_command_allow_rules("click,scroll,shell:run,rm -rf") == ["click", "scroll"]
    assert cua_command_allow_rules("click,click") == ["click"]
    monkeypatch.setenv("FOXCLAW_CUA_COMMANDS", "type,unknown")
    assert cua_command_allow_rules() == ["type"]


def test_filter_commands_marks_disallowed_as_invalid_and_never_widens():
    cmds = [parse_command_line("click 1 2"), parse_command_line("scroll down 1")]
    out = filter_commands(cmds, ["scroll"])
    assert out[0].kind == "invalid" and "不在允许清单内" in out[0].error
    assert out[1].action == "mouse:scroll"
    assert all(c.kind == "invalid" for c in filter_commands(cmds, []))
    assert filter_commands(cmds, None)[0].action == "mouse:click"


def test_instant_allowed_maps_rules_to_base_commands():
    from foxclaw.desktop.cua_instant import InstantCommandMatcher
    m = InstantCommandMatcher()
    assert instant_allowed(m.match("向下滚动 2"), ["scroll"]) is True
    assert instant_allowed(m.match("下一页"), ["scroll"]) is True
    assert instant_allowed(m.match("放大"), ["press"]) is True
    assert instant_allowed(m.match('输入 "hi"'), ["type"]) is True
    assert instant_allowed(m.match("点击 1 2"), ["click"]) is True
    assert instant_allowed(m.match("点击 1 2"), ["scroll"]) is False
    assert instant_allowed(m.match("再来一次"), ["click"]) is True
    assert instant_allowed(m.match("再来一次"), ["scroll"]) is False


async def test_runtime_rejects_disallowed_command_and_instant_without_execution():
    boundary = _Boundary()
    rt = _runtime(boundary, ["scroll"])
    cmds, _ = parse_command_lines(script="click 1 2\nscroll down 1\n")
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1", mode="drive")
    assert out["status"] == "rejected_command" and boundary.calls == []
    r = await rt.run_instant("下一页", frame_id="f1", mode="drive")
    assert r["status"] == "executed" and [c[0] for c in boundary.calls] == ["mouse:scroll"]
    r2 = await rt.run_instant("点击 1 2", frame_id="f1", mode="drive")
    assert r2["status"] == "rejected_command" and len(boundary.calls) == 1
    assert rt.status()["allowed_commands"] == ["scroll"]


async def test_runtime_none_allows_nothing_even_for_planner():
    boundary = _Boundary()
    from foxclaw.desktop.cua_planner import CuaPlanner
    planner = CuaPlanner(stream_fn=lambda m: iter(['type "x"\n']))
    rt = _runtime(boundary, [])
    rt.planner = planner
    out = await rt.plan_and_run(frame_id="f1", task_goal="t", mode="drive")
    assert out["status"] == "rejected_command" and boundary.calls == []
