"""Phase 3: 运行模式强制、用户接管/急停、即时命令、元素/坐标校验。"""
import asyncio

import pytest

from foxclaw.desktop.cua_commands import parse_command_line
from foxclaw.desktop.cua_instant import InstantCommandMatcher
from foxclaw.desktop.cua_locate import ElementValidator
from foxclaw.desktop.cua_modes import (MODE_BACKGROUND, MODE_DRIVE, MODE_DRY_RUN,
                                       MODE_GUIDE, default_mode, enforce)
from foxclaw.desktop.cua_takeover import (PhysicalInputMonitor, TakeoverController,
                                          TakeoverDetector, TakeoverSignal)
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.core.confirm_nonce import ConfirmationBroker
from foxclaw.skills.cua_stream import cua_stream_act
from foxclaw.skills.desktop import desktop_act as real_desktop_act
from foxclaw.skills.permission import PermissionRules, evaluate as perm_evaluate

pytestmark = pytest.mark.anyio


# ── 模式 ──

def test_mode_enforcement_matrix():
    assert default_mode("cli") == MODE_DRY_RUN
    assert default_mode("app") == MODE_BACKGROUND
    assert enforce("bogus", "mouse:click")["allowed"] is False

    # guide: 只读探测可放行，执行命令全部拒绝
    assert enforce(MODE_GUIDE, "ui:locate")["allowed"] is True
    assert enforce(MODE_GUIDE, "ui:tree")["allowed"] is True
    for act in ("mouse:click", "keyboard:type", "ui:invoke", "shell:run", "window:focus"):
        r = enforce(MODE_GUIDE, act)
        assert r["allowed"] is False and r["blocked"] is True

    # background: 不动指针、不抢前台、不直接发键盘；UIA 直接操作可用
    for act in ("mouse:click", "mouse:scroll", "keyboard:type", "ui:click", "window:focus"):
        r = enforce(MODE_BACKGROUND, act)
        assert r["allowed"] is False and r["blocked"] is True
    assert enforce(MODE_BACKGROUND, "ui:invoke")["allowed"] is True
    assert enforce(MODE_BACKGROUND, "ui:set_value")["allowed"] is True

    assert enforce(MODE_DRY_RUN, "mouse:click")["dry_run"] is True
    assert enforce(MODE_DRIVE, "mouse:click")["allowed"] is True


def _gate():
    return PolicyGate(action_evaluator=perm_evaluate)


async def test_desktop_act_guide_and_background_and_drive():
    calls = []
    broker = ConfirmationBroker()
    gate = _gate()

    async def act(action, args):
        calls.append((action, args))
        return {"ok": True}

    async def call(action, args, *, rules=None, mode="", confirmed=False,
                   confirm_nonce="", **kw):
        return await real_desktop_act(
            gate, act, action, args, rules=rules, confirms=broker, mode=mode,
            confirmed=confirmed, confirm_nonce=confirm_nonce, **kw)

    # guide: 不产生输入动作，即使动作本来需确认
    r = await call("mouse:click", {"x": 1, "y": 2}, mode=MODE_GUIDE)
    assert r["ok"] is False and r["denied"] is True and r["mode_blocked"] is True
    assert calls == []

    # dry_run: 不产生输入动作，展示将执行/需确认状态
    r = await call("ui:locate", {"locator": {"index": 0}}, mode=MODE_DRY_RUN)
    assert r["ok"] is True and r["dry_run"] is True and r["executed"] is False
    assert r["would_execute"] is True and calls == []

    r = await call("mouse:click", {"x": 1, "y": 2}, mode=MODE_DRY_RUN)
    assert r["dry_run"] is True and r["requires_confirmation"] is True and calls == []

    # background: 键鼠/前台动作拒绝；UIA invoke 确认后放行并真正执行
    r = await call("mouse:click", {"x": 1, "y": 2}, mode=MODE_BACKGROUND)
    assert r["ok"] is False and r["mode_blocked"] is True and calls == []
    first = await call("ui:invoke", {"locator": {"index": 0}}, mode=MODE_BACKGROUND)
    assert first["level"] == "confirm" and first["confirm_nonce"]
    r = await call("ui:invoke", {"locator": {"index": 0}}, mode=MODE_BACKGROUND,
                   confirmed=True, confirm_nonce=first["confirm_nonce"])
    assert r["ok"] is True and calls == [("ui:invoke", {"locator": {"index": 0}})]

    # drive: 显式开启 + 确认后可正常执行
    calls.clear()
    first = await call("mouse:click", {"x": 1, "y": 2}, mode=MODE_DRIVE)
    assert first["level"] == "confirm"
    r = await call("mouse:click", {"x": 1, "y": 2}, mode=MODE_DRIVE,
                   confirmed=True, confirm_nonce=first["confirm_nonce"])
    assert r["ok"] is True and calls == [("mouse:click", {"x": 1, "y": 2})]

    # 未知模式 fail-closed
    calls.clear()
    r = await call("mouse:click", {"x": 1, "y": 2}, mode="weird")
    assert r["ok"] is False and r["denied"] is True and calls == []


async def test_guide_and_dry_run_mode_in_stream_loop():
    class Boundary:
        def __init__(self):
            self.calls = []

        async def __call__(self, action, args, **kwargs):
            self.calls.append((action, args, kwargs))
            return await real_desktop_act(
                _gate(), lambda a, ar: asyncio.sleep(0, result={"ok": True}),
                action, args, rules=PermissionRules(allow=["desktop:mouse:click"]),
                confirms=ConfirmationBroker(), **kwargs)

    from foxclaw.desktop.cua_commands import CommandStreamParser
    p = CommandStreamParser()
    cmds = p.feed("click 1 2\nclick 3 4\n")
    b = Boundary()
    out = await cua_stream_act(b, cmds, plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", mode=MODE_GUIDE)
    assert out["status"] == "blocked" and out["trace"][-1]["event"] == "blocked"
    assert len(b.calls) == 1

    # dry_run: 结果不被误报为 executed
    async def dry_boundary(action, args, **kwargs):
        return {"ok": True, "dry_run": True, "executed": False, "mode": kwargs.get("mode")}

    from foxclaw.desktop.cua_commands import CommandStreamParser
    p_dry = CommandStreamParser()
    cmds_dry = p_dry.feed("click 1 2\nclick 3 4\n")
    out_dry = await cua_stream_act(dry_boundary, cmds_dry, plan_frame_id="f1",
                                   current_frame_id_fn=lambda: "f1", mode=MODE_DRY_RUN)
    assert out_dry["ok"] is True and out_dry["status"] == "dry_run"
    assert all(t["event"] == "dry_run" for t in out_dry["trace"])

    # 模型命令不能切换模式：语法里没有 mode 命令
    assert parse_command_line("mode drive").kind == "invalid"


# ── 用户接管 / 急停 ──

def test_double_esc_and_input_tolerance():
    clock = {"t": 10.0}
    det = TakeoverDetector(double_esc_window=0.6, pointer_tolerance_px=5,
                           now_fn=lambda: clock["t"])
    assert det.handle_esc() is None
    clock["t"] += 0.3
    sig = det.handle_esc()
    assert sig is not None and sig.kind == "double_esc" and sig.action == "cancel"
    # 超时不算双击
    clock["t"] += 2.0
    assert det.handle_esc() is None
    clock["t"] += 0.9
    assert det.handle_esc() is None

    # 普通键盘：drive/dry_run 暂停；background/guide 忽略
    assert det.handle_key("a", mode="drive", now=20.0).action == "pause"
    assert det.handle_key("a", mode="dry_run", now=21.0).action == "pause"
    assert det.handle_key("a", mode="background", now=22.0) is None
    # 背景模式下双 Esc 仍有效
    assert det.handle_key("esc", mode="background", now=30.0) is None
    sig = det.handle_key("esc", mode="background", now=30.2)
    assert sig is not None and sig.action == "cancel"

    # 指针：微小抖动忽略，超过容差才接管
    d2 = TakeoverDetector(pointer_tolerance_px=5, now_fn=lambda: 1.0)
    assert d2.handle_pointer((100, 100), mode="drive") is None
    assert d2.handle_pointer((103, 102), mode="drive") is None
    assert d2.handle_pointer((120, 100), mode="drive").action == "pause"
    d3 = TakeoverDetector(pointer_tolerance_px=5, now_fn=lambda: 1.0)
    d3.handle_pointer((100, 100), mode="background")
    assert d3.handle_pointer((200, 200), mode="background") is None


def test_takeover_controller_release_and_explicit_resume():
    released = []
    ctrl = TakeoverController(release_fn=lambda: released.append(1))
    assert ctrl.is_cancelled() is False
    sig = ctrl.request(TakeoverSignal(kind="double_esc", action="cancel"))
    assert sig.action == "cancel" and ctrl.is_cancelled() is True
    assert released == [1] and ctrl.reason() == "double_esc"
    assert ctrl.resume() is False and ctrl.is_cancelled() is True
    assert ctrl.resume(confirmed=True) is True and ctrl.is_cancelled() is False


def test_physical_input_monitor_double_esc_poll():
    clock = {"t": 1.0}
    det = TakeoverDetector(double_esc_window=0.6, now_fn=lambda: clock["t"])
    released = []
    ctrl = TakeoverController(release_fn=lambda: released.append(1))
    state = {"esc": False}

    def key_state(vk):
        return state["esc"] if vk == 0x1B else False

    mon = PhysicalInputMonitor(det, ctrl, mode="background",
                               key_state_fn=key_state, cursor_fn=lambda: None)

    def poll(esc, dt):
        state["esc"] = esc
        clock["t"] += dt
        return mon.poll_once()

    assert poll(True, 0.0) is None      # 第一次按下
    assert poll(False, 0.1) is None    # 松开
    sig = poll(True, 0.1)              # 第二次按下（窗口内）
    assert sig is not None and sig.kind == "double_esc"
    assert ctrl.is_cancelled() is True and released == [1]


async def test_stream_loop_respects_takeover_controller():
    ctrl = TakeoverController(release_fn=lambda: None)
    ctrl.request("user_takeover")
    calls = []

    class Boundary:
        async def __call__(self, action, args, **kwargs):
            calls.append(action)
            return {"ok": True}

    from foxclaw.desktop.cua_commands import CommandStreamParser
    p = CommandStreamParser()
    out = await cua_stream_act(Boundary(), p.feed("click 1 2\nclick 3 4\n"),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f1",
                               takeover=ctrl)
    assert out["status"] == "cancelled" and calls == []


# ── 即时命令 ──

def test_instant_matcher_local_commands_and_repeat():
    m = InstantCommandMatcher()
    r = m.match("scroll down")
    assert r["rule"] == "scroll" and r["command"].action == "mouse:scroll"
    assert r["command"].args == {"dx": 0, "dy": -120}
    r = m.match("往下滚 3")
    assert r["command"].args == {"dx": 0, "dy": -360}
    r = m.match("a little more")
    assert r["rule"] == "scroll_more" and r["command"].args == {"dx": 0, "dy": -480}
    r = m.match("again")
    assert r["rule"] == "repeat" and r["command"].args == {"dx": 0, "dy": -480}

    assert m.match("page down")["command"].args["dy"] < 0
    assert m.match("zoom in")["command"].args == {"keys": ["ctrl", "plus"]}
    assert m.match("next tab")["command"].args == {"keys": ["ctrl", "tab"]}
    assert m.match("press ctrl+c")["command"].action == "keyboard:hotkey"
    assert m.match("click 5 6")["command"].args == {"x": 5, "y": 6}
    assert m.match("click #3")["command"].action == "ui:click"
    assert m.match("find 确定")["command"].action == "ui:locate"
    assert m.match("type hello world")["command"].args == {"text": "hello world"}
    # 未命中不猜测：交给模型/标准链路
    assert m.match("帮我订一张去上海的机票") is None
    assert m.match("open notepad") is None
    assert m.match("press ctrl+notakey") is None


async def test_instant_command_still_goes_through_same_boundary():
    m = InstantCommandMatcher()
    calls = []

    class Boundary:
        async def __call__(self, action, args, **kwargs):
            calls.append((action, args, kwargs))
            return {"ok": True}

    r = m.match("scroll down 2")
    out = await cua_stream_act(Boundary(), [r["command"]], plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1")
    assert out["status"] == "executed"
    assert calls == [("mouse:scroll", {"dx": 0, "dy": -240},
                      {"confirmed": False, "confirm_nonce": ""})]

    # 高风险即时输入仍由 Decider 触发确认要求
    calls2 = []

    class Boundary2:
        async def __call__(self, action, args, **kwargs):
            calls2.append(kwargs)
            return {"ok": True, "confirm_nonce": "n"} if kwargs.get("require_confirm") \
                else {"ok": True}

    r = m.match("type password123")
    from foxclaw.desktop.cua_decider import CuaDecider
    out = await cua_stream_act(Boundary2(), [r["command"]], plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", decider=CuaDecider())
    assert calls2[0]["require_confirm"] is True
    assert out["status"] == "confirm_required"


# ── 元素 / 坐标校验 ──

def _tree(name="Save", etype="Button", aid="save_btn", index=0, rect=(10, 10, 100, 30)):
    return {"ok": True, "elements": [{
        "index": index, "name": name, "type": etype,
        "automation_id": aid, "rect": list(rect)}]}


def test_element_validator_rechecks_identity_and_sensitive_fields():
    current = {"tree": _tree()}
    v = ElementValidator(tree_fn=lambda target="": current["tree"],
                         allowed_region={"x": 0, "y": 0, "width": 300, "height": 200})

    # 未观测基线 → 拒绝
    assert v.validate("ui:click", {"locator": {"index": 0}})["ok"] is False

    v.record_tree(_tree())
    assert v.validate("ui:click", {"locator": {"index": 0}})["ok"] is True
    assert v.validate("ui:set_value", {"locator": {"name": "Save"},
                                       "value": "x"})["ok"] is False  # Button 非文本控件

    # 元素身份变化/消失 → 拒绝
    current["tree"] = _tree(name="Cancel")
    assert v.validate("ui:click", {"locator": {"index": 0}})["ok"] is False
    current["tree"] = {"ok": True, "elements": []}
    assert v.validate("ui:click", {"locator": {"index": 0}})["ok"] is False

    # 敏感密码字段拒绝
    current["tree"] = _tree(name="Password", aid="pwd")
    assert v.validate("ui:invoke", {"locator": {"name": "Password"}})["ok"] is False

    # 不在允许区域 → 拒绝
    current["tree"] = _tree(index=1, rect=(500, 500, 50, 20))
    v2 = ElementValidator(tree_fn=lambda target="": current["tree"],
                          allowed_region={"x": 0, "y": 0, "width": 300, "height": 200})
    v2.record_tree(_tree(index=1, rect=(500, 500, 50, 20)))
    assert v2.validate("ui:click", {"locator": {"index": 1}})["ok"] is False

    # 元素树不可用 fail-closed
    v3 = ElementValidator(tree_fn=lambda target="": {"ok": False})
    v3.record_tree(_tree())
    assert v3.validate("ui:click", {"locator": {"index": 0}})["ok"] is False

    # set_value 文本控件需要类型为 Edit/Document
    current["tree"] = _tree(name="Input", etype="Edit", aid="edit1")
    v4 = ElementValidator(tree_fn=lambda target="": current["tree"])
    assert v4.validate("ui:set_value", {"locator": {"name": "Input"},
                                        "value": "hello"})["ok"] is True
    assert v4.validate("ui:locate", {"locator": {"name": "密码"}})["ok"] is False


def test_coordinate_validator_requires_find_baseline_and_tolerance():
    v = ElementValidator(tree_fn=lambda target="": None, tolerance=12)
    assert v.validate("mouse:click", {"x": 100, "y": 100})["ok"] is False
    v.observe_result("ui:locate", {"locator": {"name": "Save"}},
                     {"ok": True, "name": "Save", "type": "Button",
                      "center": [100, 100], "rect": [80, 90, 40, 20]})
    assert v.validate("mouse:click", {"x": 105, "y": 103})["ok"] is True
    assert v.validate("mouse:double_click", {"x": 112, "y": 100})["ok"] is True
    assert v.validate("mouse:click", {"x": 200, "y": 200})["ok"] is False
    # drag 两端都要落在 find 邻近范围
    assert v.validate("mouse:drag", {"x": 100, "y": 100,
                                     "x2": 200, "y2": 200})["ok"] is False
    v.observe_result("ui:locate", {"locator": {"name": "Drop"}},
                     {"ok": True, "center": [200, 200]})
    assert v.validate("mouse:drag", {"x": 100, "y": 100,
                                     "x2": 205, "y2": 198})["ok"] is True
    # 允许区域
    v2 = ElementValidator(tolerance=500,
                          allowed_region={"x": 0, "y": 0, "width": 150, "height": 150})
    v2.observe_result("ui:locate", {}, {"ok": True, "center": [100, 100]})
    assert v2.validate("mouse:click", {"x": 200, "y": 200})["ok"] is False


async def test_stream_loop_validator_blocks_unvalidated_and_records_find():
    calls = []

    class Boundary:
        async def __call__(self, action, args, **kwargs):
            calls.append((action, args))
            if action == "ui:locate":
                return {"ok": True, "name": "Save", "type": "Button",
                        "center": [100, 100], "rect": [90, 90, 20, 20]}
            return {"ok": True}

    v = ElementValidator(tree_fn=lambda target="": None, tolerance=12)
    from foxclaw.desktop.cua_commands import CommandStreamParser
    p = CommandStreamParser()
    cmds = p.feed('find "Save"\nclick 104 101\nclick 500 500\nclick 1 2\n')
    out = await cua_stream_act(Boundary(), cmds, plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", validator=v)
    assert out["status"] == "validation_failed"
    assert [c[0] for c in calls] == ["ui:locate", "mouse:click"]
    traces = [t for t in out["trace"] if t["event"] == "validation_failed"]
    assert traces and traces[0]["line_no"] == 3
