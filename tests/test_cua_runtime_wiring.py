"""阶段1：观察流变化门控、流式规划命令循环、即时指令与用户接管的 production 接线。"""
import base64
import io

import pytest

from foxclaw.desktop.cua_runtime import CuaRuntime, parse_command_lines
from foxclaw.desktop.cua_decider import CuaDecider
from foxclaw.desktop.cua_planner import CuaPlanner
from foxclaw.desktop.cua_takeover import (PhysicalInputMonitor, TakeoverController,
                                          TakeoverDetector)
from foxclaw.desktop.frame_stream import FrameStream
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.observation import ObservationRules, evaluate_observation

pytestmark = pytest.mark.anyio


def _png(color=(10, 20, 30)) -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _Clock:
    def __init__(self):
        self.wall = 1000.0
        self.mono = 5.0

    def wall_fn(self):
        return self.wall

    def mono_fn(self):
        return self.mono


def _stream(capture, clock, *, rules=None):
    gate = PolicyGate(observation_evaluator=evaluate_observation)
    return FrameStream(
        gate, capture, rules=rules or ObservationRules(allow=["screen:*"]),
        wall_fn=clock.wall_fn, now_fn=clock.mono_fn)


class _Boundary:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        r = self.responses.get(action, {"ok": True})
        return r(action, args, kwargs) if callable(r) else dict(r)


def _runtime(boundary=None, *, planner=None, monitor_factory=None, clock=None):
    clock = clock or _Clock()
    image = {"data": _png(), "width": 8, "height": 8, "format": "png"}
    stream = _stream(lambda **kw: {"ok": True, "image": image}, clock)
    return CuaRuntime(
        desktop_act=boundary or _Boundary(), frame_stream=stream,
        planner=planner, monitor_factory=monitor_factory,
        validator=None, decider=CuaDecider())


def test_parse_command_lines_bounds_and_rejects_ambiguous_input():
    cmds, err = parse_command_lines(script='type "hi"\nclick 1 2\n')
    assert err == "" and [c.action for c in cmds] == ["keyboard:type", "mouse:click"]
    cmds, err = parse_command_lines(commands=["scroll down 1", "wait"])
    assert err == "" and [c.action or c.kind for c in cmds] == ["mouse:scroll", "wait"]
    assert parse_command_lines(script="click 1 2", commands=["wait"])[1]
    assert "上限" in parse_command_lines(commands=["wait"] * 65)[1]
    assert "无效" in parse_command_lines(commands=["click 1 2\nclick 3 4"])[1]
    assert parse_command_lines()[1] == "未提供命令"


async def test_capture_frame_wires_change_gate_and_hides_raw_image():
    clock = _Clock()
    images = iter([_png((1, 2, 3)), _png((1, 2, 3)), _png((250, 1, 1))])
    stream = _stream(lambda **kw: {"ok": True, "image": {
        "data": next(images), "width": 8, "height": 8, "format": "png"}}, clock)
    rt = CuaRuntime(desktop_act=_Boundary(), frame_stream=stream,
                    decider=CuaDecider())
    lease = stream.open_lease("full")["lease_id"]
    f1 = await rt.capture_frame(lease)
    assert f1["ok"] is True and f1["change"]["status"] == "CHANGE"
    assert f1["wakeup"]["action"] == "reevaluate_subgoal"
    assert "image_b64" not in f1["public"]
    assert rt.current_frame_id(lease) == f1["frame_id"]
    # 未变化且在心跳窗口内 → 不产生新帧/新唤醒
    f2 = await rt.capture_frame(lease)
    assert f2["ok"] is False and f2["status"] == "no_new_frame"
    assert f2["frame_id"] == f1["frame_id"]
    clock.mono += 10.0
    f3 = await rt.capture_frame(lease)
    assert f3["ok"] is True and f3["frame_id"] != f1["frame_id"]
    assert f3["wakeup"] is not None


async def test_run_commands_routes_through_boundary_and_strips_confirmation():
    boundary = _Boundary()
    rt = _runtime(boundary)
    cmds, _ = parse_command_lines(script='wait\ntype "hi"\nclick 1 2\nclick 3 4\n')
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1",
                                session="s1", mode="drive",
                                confirmed=True, confirm_nonce="caller")
    assert out["ok"] is True and out["status"] == "executed"
    assert [c[0] for c in boundary.calls] == ["keyboard:type", "mouse:click", "mouse:click"]
    assert all(c[2]["confirmed"] is False and c[2]["confirm_nonce"] == ""
               and c[2]["session"] == "s1" and c[2]["mode"] == "drive"
               for c in boundary.calls)
    assert rt.monitor is None  # 结束后不残留轮询线程


async def test_frame_change_mid_plan_discards_remaining_commands():
    boundary = _Boundary()
    rt = _runtime(boundary)
    cmds, _ = parse_command_lines(script="click 1 2\nclick 3 4\n")
    state = {"frame": "f1"}

    async def act(action, args, **kwargs):
        r = await boundary(action, args, **kwargs)
        state["frame"] = "f2"
        return r

    rt.desktop_act = act
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: state["frame"],
                                mode="drive")
    assert out["status"] == "plan_stale" and out["ok"] is False
    assert [c[0] for c in boundary.calls] == ["mouse:click"]


async def test_background_mode_blocks_pointer_and_deny_stops_immediately():
    from foxclaw.core.confirm_nonce import ConfirmationBroker
    from foxclaw.skills.desktop import desktop_act as real_desktop_act
    from foxclaw.skills.permission import PermissionRules, evaluate as perm_evaluate

    executed = []
    broker = ConfirmationBroker()
    gate = PolicyGate(action_evaluator=perm_evaluate)

    async def executor(action, args):
        executed.append((action, args))
        return {"ok": True}

    async def boundary(action, args, **kwargs):
        return await real_desktop_act(
            gate, executor, action, args,
            rules=PermissionRules(deny=["desktop:mouse:*"]),
            confirms=broker, **kwargs)

    rt = CuaRuntime(desktop_act=boundary, frame_stream=_stream(
        lambda **kw: {"ok": True, "image": {
            "data": _png(), "width": 8, "height": 8, "format": "png"}}, _Clock()),
        decider=CuaDecider())
    cmds, _ = parse_command_lines(script="click 1 2\nclick 3 4\n")
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1", mode="background")
    assert out["status"] == "blocked" and executed == []
    assert any(t["event"] == "blocked" for t in out["trace"])


async def test_takeover_cancels_and_resume_requires_explicit_confirmation():
    boundary = _Boundary()
    rt = _runtime(boundary)
    cmds, _ = parse_command_lines(script="click 1 2\nclick 3 4\n")
    assert rt.request_takeover("double-esc")["status"] == "takeover"
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1", mode="drive")
    assert out["status"] == "cancelled" and boundary.calls == []
    assert rt.resume(confirmed=False)["denied"] is True
    assert rt.takeover.is_cancelled() is True
    assert rt.resume(confirmed=True)["ok"] is True
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1", mode="drive")
    assert out["status"] == "executed" and len(boundary.calls) == 2


async def test_monitor_wires_physical_input_and_invalid_mode_fails_closed():
    boundary = _Boundary()
    created = []

    esc = {"down": True}

    def factory(detector, controller, *, mode):
        mon = PhysicalInputMonitor(
            detector, controller, mode=mode,
            key_state_fn=lambda vk: vk == 0x1B and esc["down"],
            cursor_fn=lambda: (0, 0))
        created.append(mon)
        return mon

    rt = _runtime(boundary, monitor_factory=factory)
    assert rt.start_monitor("not-a-mode") is False
    assert rt.start_monitor("background", pinned=True) is True
    assert rt.status()["monitor_running"] is True
    # 背景模式下双 Esc 触发取消；未显式确认前恢复失败
    assert created[0].poll_once() is None
    esc["down"] = False
    assert created[0].poll_once() is None
    esc["down"] = True
    sig = created[0].poll_once()
    assert sig is not None and sig.detail == "double-esc"
    assert rt.takeover.is_cancelled() is True
    assert rt.resume(confirmed=True)["ok"] is True
    assert rt.stop_monitor() is True and rt.status()["monitor_running"] is False


async def test_instant_commands_use_same_boundary_without_model():
    boundary = _Boundary()
    rt = _runtime(boundary, planner=CuaPlanner(stream_fn=lambda m: iter(["click 9 9\n"])))
    r = await rt.run_instant("向下滚动 2", frame_id="f1", mode="drive")
    assert r["status"] == "executed" and [c[0] for c in boundary.calls] == ["mouse:scroll"]
    assert boundary.calls[0][1]["dy"] == -240
    r2 = await rt.run_instant("帮我写一封邮件", frame_id="f1", mode="drive")
    assert r2["status"] == "no_match" and len(boundary.calls) == 1


def test_build_cua_runtime_wires_router_stream_planner():
    from types import SimpleNamespace
    from foxclaw.desktop.cua_runtime import build_cua_runtime

    seen = {}

    class _Router:
        is_stub = False
        chunks = ["click 1 2"]

        def stream(self, system, messages, max_tokens=2048, agent_id="", **kw):
            seen.update({"system": system, "messages": messages,
                         "agent_id": agent_id})
            yield from self.chunks

    os_inst = SimpleNamespace(
        router=_Router(), desktop_act=None, frame_stream=None,
        desktop_service=None)
    rt = build_cua_runtime(os_inst)
    assert rt.planner is not None and rt.planner.active() is True
    assert rt.status()["planner_active"] is True
    cmds = list(rt.planner.commands("打开设置", frame_id="f1"))
    assert [(c.action, c.args) for c in cmds] == [("mouse:click", {"x": 1, "y": 2})]
    assert seen["agent_id"] == "cua_planner"
    assert "desktop planner" in seen["system"].lower()
    assert "打开设置" in seen["messages"][0]["content"]

    stub = SimpleNamespace(
        router=SimpleNamespace(is_stub=True), desktop_act=None,
        frame_stream=None, desktop_service=None)
    assert build_cua_runtime(stub).planner is None


async def test_planner_commands_run_through_same_boundary_when_configured():
    boundary = _Boundary()
    planner = CuaPlanner(stream_fn=lambda m: iter(['type "ok"\nclick 1 2\n']))
    rt = _runtime(boundary, planner=planner)
    out = await rt.plan_and_run(frame_id="f1", task_goal="打开设置", mode="drive")
    assert out["status"] == "executed"
    assert [c[0] for c in boundary.calls] == ["keyboard:type", "mouse:click"]
    rt2 = _runtime(_Boundary())
    assert (await rt2.plan_and_run(frame_id="f1", task_goal="t"))["status"] == "planner_unavailable"


async def test_api_wiring_lease_frame_stream_instant_plan_and_takeover(monkeypatch):
    import foxclaw.api as _api
    from foxclaw.api.routes.desktop import (
        CuaInstantPayload, CuaPlanPayload, CuaStreamPayload, CuaTakeoverPayload,
        ObserveFramePayload, ObserveLeasePayload, desktop_cua_instant,
        desktop_cua_plan, desktop_cua_stream, desktop_cua_takeover,
        desktop_observe_frame, desktop_observe_lease, desktop_observe_revoke)
    assert CuaStreamPayload(frame_id="f").mode == "dry_run"
    assert CuaInstantPayload(text="x", frame_id="f").mode == "dry_run"
    assert CuaPlanPayload(frame_id="f").mode == "dry_run"

    boundary = _Boundary()
    planner = CuaPlanner(stream_fn=lambda m: iter(['type "hello"\n']))
    rt = _runtime(boundary, planner=planner)
    monkeypatch.setattr(_api, "os_instance",
                        lambda: type("OS", (), {"frame_stream": rt.frame_stream,
                                                "cua_runtime": rt})())
    lease = (await desktop_observe_lease(ObserveLeasePayload(scope="full")))
    assert lease["ok"] is True and lease["lease_id"]
    f1 = await desktop_observe_frame(ObserveFramePayload(lease_id=lease["lease_id"]))
    assert f1["ok"] is True and f1["frame_id"]
    assert "image_b64" not in f1["public"]
    fid = f1["frame_id"]
    # 无效帧/裸帧均拒绝
    r_bad = await desktop_cua_stream(CuaStreamPayload(frame_id="f_unknown",
                                                      commands=["click 1 2"]))
    assert r_bad["code"] == "frame_unbound"
    # 正常命令流
    r = await desktop_cua_stream(CuaStreamPayload(frame_id=fid,
                                                  commands=["click 1 2", "done"],
                                                  session="s1", mode="drive"))
    assert r["status"] == "done_candidate" and [c[0] for c in boundary.calls] == ["mouse:click"]
    # 租约与帧不匹配拒绝
    r_mm = await desktop_cua_stream(CuaStreamPayload(frame_id=fid, lease_id="other",
                                                     commands=["click 1 2"]))
    assert r_mm["code"] == "lease_mismatch"
    # 即时指令与规划器
    r_i = await desktop_cua_instant(CuaInstantPayload(text="下一页", frame_id=fid, mode="drive"))
    assert r_i["status"] == "executed" and boundary.calls[-1][0] == "mouse:scroll"
    r_p = await desktop_cua_plan(CuaPlanPayload(frame_id=fid, task="t", mode="drive"))
    assert r_p["status"] == "executed" and boundary.calls[-1][0] == "keyboard:type"
    # 接管与显式恢复
    r_t = await desktop_cua_takeover(CuaTakeoverPayload(action="cancel", reason="esc"))
    assert r_t["status"] == "takeover"
    assert (await desktop_cua_takeover(CuaTakeoverPayload(action="resume")))["denied"] is True
    assert (await desktop_cua_takeover(CuaTakeoverPayload(action="resume", confirmed=True)))["ok"] is True
    assert (await desktop_cua_takeover(CuaTakeoverPayload(action="status")))["cancelled"] is False
    assert (await desktop_observe_revoke(lease["lease_id"]))["ok"] is True


def test_agent_input_suppression_resyncs_pointer_baseline():
    clock = {"t": 1.0}
    det = TakeoverDetector(pointer_tolerance_px=5, now_fn=lambda: clock["t"])
    released = []
    ctrl = TakeoverController(release_fn=lambda: released.append(1))
    state = {"cursor": (100, 100), "keys": set()}
    mon = PhysicalInputMonitor(
        det, ctrl, mode="drive",
        key_state_fn=lambda vk: vk in state["keys"],
        cursor_fn=lambda: state["cursor"])
    assert mon.poll_once() is None
    with mon.agent_input():
        state["cursor"] = (400, 400)
        state["keys"].add(0x01)
        assert mon.poll_once() is None  # Agent 注入期间不判定人类接管
    state["keys"].clear()
    assert mon.poll_once() is None  # 基线已同步，Agent 自己的位移不误触发
    assert ctrl.is_cancelled() is False
    state["cursor"] = (520, 400)
    sig = mon.poll_once()
    assert sig is not None and sig.kind == "user_input"
    assert ctrl.is_cancelled() is True and released == [1]


async def test_desktop_act_auto_monitors_and_blocks_after_physical_takeover():
    from foxclaw.core.confirm_nonce import ConfirmationBroker
    from foxclaw.kernel.policy_gate import PolicyGate
    from foxclaw.skills.desktop import desktop_act as real_desktop_act
    from foxclaw.skills.permission import PermissionRules, evaluate as perm_evaluate

    state = {"cursor": (10, 10)}
    created = []

    def factory(detector, controller, *, mode):
        mon = PhysicalInputMonitor(
            detector, controller, mode=mode,
            key_state_fn=lambda vk: False,
            cursor_fn=lambda: state["cursor"], poll_interval=0.01)
        created.append(mon)
        return mon

    executed = []
    gate = PolicyGate(action_evaluator=perm_evaluate)
    broker = ConfirmationBroker()
    rt = _runtime(_Boundary(), monitor_factory=factory)

    async def raw_act(action, args):
        executed.append((action, args))
        return {"ok": True}

    async def boundary(action, args, **kwargs):
        return await real_desktop_act(
            gate, raw_act, action, args,
            rules=PermissionRules(allow=["desktop:mouse:click"]),
            confirms=broker, takeover_guard=lambda: rt, **kwargs)

    owner = object()
    rt.register_owner(owner)

    async def click(args):
        first = await boundary("mouse:click", args, mode="drive")
        if not first.get("ok") and first.get("confirm_nonce"):
            return await boundary("mouse:click", args, mode="drive",
                                  confirmed=True,
                                  confirm_nonce=first["confirm_nonce"])
        return first

    r = await click({"x": 1, "y": 2})
    assert r["ok"] is True and executed == [("mouse:click", {"x": 1, "y": 2})]
    assert rt.status()["monitor_running"] is True
    assert rt.status()["auto_monitoring"] is True
    mon = created[-1]
    state["cursor"] = (200, 200)  # 人类移动指针
    mon.poll_once()
    assert rt.is_taken_over() is True
    r2 = await click({"x": 3, "y": 4})
    assert r2["denied"] is True and r2["code"] == "user_takeover"
    assert executed == [("mouse:click", {"x": 1, "y": 2})]
    assert rt.resume(confirmed=False)["denied"] is True
    assert rt.resume(confirmed=True)["ok"] is True
    r3 = await click({"x": 5, "y": 6})
    assert r3["ok"] is True and len(executed) == 2
    rt.unregister_owner(owner)
    assert rt.status()["monitor_running"] is False


async def test_run_commands_does_not_clobber_pinned_monitor():
    boundary = _Boundary()

    def factory(detector, controller, *, mode):
        return type("M", (), {
            "mode": mode, "running": False,
            "start": lambda self: setattr(self, "running", True),
            "stop": lambda self: setattr(self, "running", False),
            "is_running": lambda self: self.running,
        })()

    rt = _runtime(boundary, monitor_factory=factory)
    assert rt.start_monitor("background", pinned=True) is True
    mon = rt.monitor
    cmds, _ = parse_command_lines(script="click 1 2\n")
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1", mode="drive")
    assert out["status"] == "executed"
    assert rt.monitor is mon and mon.is_running() and mon.mode == "background"
    assert rt._pinned is True
    rt.stop_monitor()


async def test_plan_and_run_and_wait_fn_do_not_block_event_loop():
    import asyncio
    import time
    from foxclaw.desktop.cua_commands import CommandStreamParser
    from foxclaw.skills.cua_stream import cua_stream_act

    def slow_stream(messages):
        time.sleep(0.15)
        yield 'click 1 2\n'

    rt = _runtime(_Boundary(), planner=CuaPlanner(stream_fn=slow_stream))
    ticks = 0

    async def ticker():
        nonlocal ticks
        for _ in range(10):
            await asyncio.sleep(0.02)
            ticks += 1

    t = asyncio.create_task(ticker())
    out = await rt.plan_and_run(frame_id="f1", task_goal="t", mode="drive")
    await t
    assert out["status"] == "executed" and ticks >= 5

    def slow_wait(cond, *, cancel_check=None):
        time.sleep(0.15)
        return {"ok": True, "status": "matched", "polls": 1}

    p = CommandStreamParser()
    cmds = p.feed('wait_for "保存"\n')
    ticks = 0
    t = asyncio.create_task(ticker())
    out = await cua_stream_act(_Boundary(), cmds, plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", mode="drive",
                               wait_fn=slow_wait)
    await t
    assert out["status"] == "executed" and ticks >= 5


def test_build_cua_runtime_planner_locks_forced_provider(monkeypatch):
    from types import SimpleNamespace
    from foxclaw.desktop.cua_runtime import build_cua_runtime

    seen = {}

    class _Router:
        is_stub = False

        def info(self):
            return {"available_providers": [
                {"provider": "qwen", "configured": True}]}

        def stream(self, system, messages, max_tokens=2048, agent_id="",
                   provider_override=None, **kw):
            seen.update({"provider_override": provider_override, **kw})
            yield 'click 1 2\n'

    monkeypatch.setenv("FOXCLAW_CUA_PROVIDER", "qwen")
    os_inst = SimpleNamespace(
        router=_Router(), desktop_act=None, frame_stream=None,
        desktop_service=None)
    rt = build_cua_runtime(os_inst)
    cmds = list(rt.planner.commands("打开设置", frame_id="f1"))
    assert [(c.action, c.args) for c in cmds] == [("mouse:click", {"x": 1, "y": 2})]
    assert seen["provider_override"] == "qwen"

    class _Unconfigured(_Router):
        def info(self):
            return {"available_providers": [
                {"provider": "qwen", "configured": False}]}

    seen.clear()
    rt2 = build_cua_runtime(SimpleNamespace(
        router=_Unconfigured(), desktop_act=None, frame_stream=None,
        desktop_service=None))
    list(rt2.planner.commands("打开设置", frame_id="f1"))
    assert seen.get("provider_override") is None


async def test_runtime_monitor_auto_starts_with_default_mode():
    boundary = _Boundary()
    created = []

    def factory(detector, controller, *, mode):
        mon = PhysicalInputMonitor(
            detector, controller, mode=mode,
            key_state_fn=lambda vk: False, cursor_fn=lambda: (0, 0))
        created.append(mon)
        return mon

    rt = _runtime(boundary, monitor_factory=factory)
    cmds, _ = parse_command_lines(script="click 1 2\n")
    out = await rt.run_commands(cmds, plan_frame_id="f1",
                                current_frame_id_fn=lambda: "f1")
    assert out["status"] == "executed" and created and created[0].mode == "dry_run"
    assert all(c[2].get("mode") == "dry_run" for c in boundary.calls)
    assert rt.monitor is None
