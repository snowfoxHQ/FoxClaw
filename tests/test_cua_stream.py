"""Phase 2: Decider 有界判断、流式命令解析、Planner 适配器、统一命令执行循环。"""
import asyncio

import pytest

from foxclaw.desktop.cua_backends import BackendRegistry
from foxclaw.desktop.cua_api_backends import build_backend
from foxclaw.desktop.cua_backend_engine import BackendEngine
from foxclaw.desktop.cua_commands import CommandStreamParser, parse_command_line
from foxclaw.desktop.cua_decider import CuaDecider
from foxclaw.desktop.cua_planner import CuaPlanner, PlannerConfig, build_messages
from foxclaw.skills.cua_act import cua_act
from foxclaw.skills.cua_stream import cua_stream_act

pytestmark = pytest.mark.anyio


# ── Decider ──

def test_decider_fail_closed_defaults_and_validation():
    def boom(q, p):
        raise RuntimeError("down")

    d = CuaDecider(backend=boom)
    assert d.assess_risk("click 1 2") == "high"
    assert d.is_complete("hello") == "wait"
    assert d.is_addressed("hi", "goal") == "uncertain"
    assert d.plan_stale("f1", "f1") == "stale"
    assert d.step_done() == "unknown"
    assert d.ask("nope")["answer"] == "unknown"

    d2 = CuaDecider(backend=lambda q, p: {"answer": "bogus"})
    assert d2.assess_risk("click 1 2") == "high"

    d3 = CuaDecider(backend=lambda q, p: "LOW")
    assert d3.assess_risk("delete everything") == "low"


def test_decider_local_heuristics():
    d = CuaDecider()
    assert d.assess_risk("click 10 20") == "medium"
    assert d.assess_risk("scroll down 3") == "low"
    assert d.assess_risk('type "password123"') == "high"
    assert d.assess_risk("send email") == "high"
    assert d.assess_risk("随便") == "high"
    assert d.is_complete("打开记事本") == "wait"
    assert d.is_complete("打开记事本。") == "ready"
    assert d.plan_stale("f1", "f1") == "fresh"
    assert d.plan_stale("f1", "f2") == "stale"
    assert d.plan_stale("f1", "f1", page_changed=True) == "stale"
    assert d.plan_stale("", "f1") == "stale"
    assert d.step_done("画面看起来完成") == "unknown"
    assert d.is_addressed("打开记事本", "打开记事本") == "yes"
    assert d.is_addressed("今天天气", "打开记事本") == "no"


# ── 命令解析 ──

def test_parse_valid_commands_normalize():
    c = parse_command_line("click 10 20")
    assert (c.kind, c.action, c.args) == ("action", "mouse:click", {"x": 10, "y": 20})
    c = parse_command_line("double_click 11 22")
    assert (c.action, c.args) == ("mouse:double_click", {"x": 11, "y": 22})
    c = parse_command_line("drag 1 2 3 4")
    assert (c.action, c.args) == ("mouse:drag",
                                  {"x": 1, "y": 2, "x2": 3, "y2": 4})
    c = parse_command_line('type "hello \\"world\\""')
    assert (c.action, c.args) == ("keyboard:type", {"text": 'hello "world"'})
    c = parse_command_line("press enter")
    assert (c.action, c.args) == ("keyboard:press", {"keys": ["enter"]})
    c = parse_command_line("press Ctrl+C")
    assert (c.action, c.args) == ("keyboard:hotkey", {"keys": ["ctrl", "c"]})
    c = parse_command_line("scroll up 3")
    assert (c.action, c.args) == ("mouse:scroll", {"dx": 0, "dy": 360})
    c = parse_command_line("scroll left 2")
    assert (c.action, c.args) == ("mouse:scroll", {"dx": -240, "dy": 0})
    c = parse_command_line("click #5")
    assert (c.action, c.args) == ("ui:click", {"locator": {"index": 5}})
    c = parse_command_line('find "确定"')
    assert (c.action, c.args) == ("ui:locate", {"locator": {"name": "确定"}})
    assert parse_command_line("wait").kind == "wait"
    assert parse_command_line("done").kind == "done"
    c = parse_command_line('ask "要提交吗？"')
    assert c.kind == "ask" and c.args["question"] == "要提交吗？"


@pytest.mark.parametrize("line", [
    "",
    "shell:run rm -rf /",
    'type "unterminated',
    "type unquoted",
    "click 1",
    "click 1 x",
    "click #0",
    "drag 1 2 3",
    "press ctrl+",
    "press ctrl+notakey",
    "press ctrl+shift+alt+win+f13",
    "scroll up 0",
    "scroll up 51",
    "scroll diagonal 2",
    "find noquote",
    "wait 1",
    'type "a\\nb"',
])
def test_parse_invalid_commands_rejected(line):
    c = parse_command_line(line)
    assert c.kind == "invalid" and not c.ok and c.error


def test_stream_parser_incremental_and_line_buffering():
    p = CommandStreamParser()
    assert p.feed("click 1") == [] and p.pending == "click 1"
    out = p.feed(" 2\n")
    assert len(out) == 1 and out[0].action == "mouse:click"
    assert out[0].args == {"x": 1, "y": 2} and out[0].line_no == 1
    # 多行 + \r\n + 空行
    out = p.feed("wait\r\n\r\nscroll down 1\nclick 9 10")
    assert [c.kind for c in out] == ["wait", "action"]
    assert p.pending == "click 9 10"
    # 末尾不完整行绝不能变成命令
    assert p.feed("\n")[0].action == "mouse:click"
    # 未知命令不猜测，原样标记 invalid
    bad = p.feed("rm -rf /\n")
    assert len(bad) == 1 and bad[0].kind == "invalid" and "未知命令" in bad[0].error


def test_stream_parser_overflow_line_is_invalid():
    p = CommandStreamParser(max_line_len=64)
    out = p.feed("click " + "1" * 100)
    assert len(out) == 1 and out[0].kind == "invalid" and "行过长" in out[0].error
    assert p.feed("\n") == []


# ── Planner ──

def test_planner_config_gating():
    assert CuaPlanner().active() is False
    cfg = PlannerConfig(url="https://api.example.com/v1", model="m", allow_cloud=False)
    assert cfg.configured is False
    assert CuaPlanner(cfg).active() is False
    cfg_cloud = PlannerConfig(url="https://api.example.com/v1", model="m", allow_cloud=True)
    assert cfg_cloud.configured is True and CuaPlanner(cfg_cloud).active() is True
    local = PlannerConfig(url="http://127.0.0.1:8000/v1", model="m")
    assert local.configured is True and local.local is True
    assert PlannerConfig(url="file:///tmp/x", model="m").configured is False


def test_planner_build_messages_is_bounded_and_history_limited():
    msgs = build_messages("打开记事本", frame_summary="summary",
                          history=[{"action": f"a{i}", "result": f"r{i}"} for i in range(9)],
                          frame_id="f_1")
    assert msgs[0]["role"] == "system" and "one command per line" in msgs[0]["content"]
    user = msgs[1]["content"]
    assert "Frame: f_1" in user and "summary" in user
    assert "a4" in user and "a3" not in user
    assert len(user) < 4000


def test_planner_streams_commands_and_drops_trailing_partial():
    chunks = ["click 1", " 2\ntype \"hi\"\n", "scroll down 1\n", "click 9"]
    planner = CuaPlanner(stream_fn=lambda messages: iter(chunks))
    assert planner.active() is True
    cmds = list(planner.commands("task", frame_id="f1"))
    assert [c.action or c.kind for c in cmds] == [
        "mouse:click", "keyboard:type", "mouse:scroll"]
    assert cmds[0].args == {"x": 1, "y": 2}
    # 取消检查在流读取时生效
    state = {"cancel": False}
    chunks2 = ["click 1 2\n", "click 3 4\n"]
    planner2 = CuaPlanner(stream_fn=lambda messages: iter(chunks2))
    out = []
    for cmd in planner2.commands("task", cancel_check=lambda: state["cancel"]):
        out.append(cmd)
        state["cancel"] = True
    assert len(out) == 1


# ── 流式执行循环 ──

class FakeBoundary:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}
        self.execute = []

    async def __call__(self, action, args, **kwargs):
        self.calls.append((action, args, kwargs))
        if action in self.responses:
            r = self.responses[action]
            if callable(r):
                return r(action, args, kwargs)
            return r
        self.execute.append((action, args))
        return {"ok": True, "decision_id": "d", "execution_backend": "local"}


def _cmds(text):
    p = CommandStreamParser()
    return p.feed(text)


async def test_stream_exec_all_actions_through_boundary_with_confirmation_stripped():
    boundary = FakeBoundary()
    text = 'wait\ntype "hi"\nclick 1 2\ndone\nclick 3 4\n'
    out = await cua_stream_act(boundary, _cmds(text), plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1",
                               task_goal="t", confirmed=True, confirm_nonce="caller",
                               session="s1")
    assert out["ok"] is True and out["status"] == "done_candidate"
    assert out["candidate_terminal"] == "done"
    assert [(c[0], c[1]) for c in boundary.calls] == [
        ("keyboard:type", {"text": "hi"}), ("mouse:click", {"x": 1, "y": 2})]
    assert all(c[2]["confirmed"] is False and c[2]["confirm_nonce"] == ""
               for c in boundary.calls)
    assert boundary.calls[0][2]["session"] == "s1"
    # done 之后剩余命令不执行
    assert len(boundary.execute) == 2


async def test_stream_confirm_pauses_and_does_not_run_later_commands():
    def resp(action, args, kwargs):
        if action == "mouse:click":
            return {"ok": False, "denied": True, "level": "confirm",
                    "confirm_nonce": "nonce-2", "confirm_expires_at": 123.0,
                    "decision_id": "d-2"}
        return {"ok": True}

    boundary = FakeBoundary({"mouse:click": resp})
    text = "type \"a\"\nclick 5 6\nclick 7 8\n"
    out = await cua_stream_act(boundary, _cmds(text), plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1")
    assert out["status"] == "confirm_required" and out["ok"] is False
    assert out["pending_actions"][0]["action"] == "mouse:click"
    assert out["pending_actions"][0]["args"] == {"x": 5, "y": 6}
    assert out["pending_actions"][0]["confirm_nonce"] == "nonce-2"
    assert [(c[0], c[1]) for c in boundary.calls] == [
        ("keyboard:type", {"text": "a"}), ("mouse:click", {"x": 5, "y": 6})]
    assert len(out["results"]) == 1


async def test_stream_deny_stops_without_retry_or_next_action():
    boundary = FakeBoundary({"mouse:click": {
        "ok": False, "denied": True, "level": "deny", "reason": "blocked"}})
    out = await cua_stream_act(boundary, _cmds("click 1 2\nclick 3 4\n"),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f1")
    assert out["ok"] is False and out["status"] == "blocked"
    assert [c[0] for c in boundary.calls] == ["mouse:click"]
    assert out["results"][0]["result"]["level"] == "deny"


async def test_stream_invalid_command_stops_before_later_actions():
    boundary = FakeBoundary()
    out = await cua_stream_act(boundary, _cmds("click 1 2\nshell:run whoami\nclick 3 4\n"),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f1")
    assert out["ok"] is False and out["status"] == "rejected_command"
    assert [c[0] for c in boundary.calls] == ["mouse:click"]


async def test_stream_plan_becomes_stale_mid_plan():
    boundary = FakeBoundary()
    state = {"frame": "f1"}

    def current():
        return state["frame"]

    # 第一条执行后画面变化 → 第二条必须丢弃
    orig = boundary.__call__

    async def wrapped(action, args, **kwargs):
        r = await orig(action, args, **kwargs)
        state["frame"] = "f2"
        return r

    out = await cua_stream_act(wrapped, _cmds("click 1 2\nclick 3 4\n"),
                               plan_frame_id="f1", current_frame_id_fn=current)
    assert out["status"] == "plan_stale" and out["ok"] is False
    assert [c[0] for c in boundary.calls] == ["mouse:click"]
    assert boundary.calls[0][1] == {"x": 1, "y": 2}


async def test_stream_plan_stale_at_start_no_execution():
    boundary = FakeBoundary()
    out = await cua_stream_act(boundary, _cmds("click 1 2\n"),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f2")
    assert out["status"] == "plan_stale" and boundary.calls == []


async def test_stream_cancel_and_ask():
    boundary = FakeBoundary()
    state = {"cancel": False}
    out = await cua_stream_act(
        boundary, _cmds("click 1 2\nclick 3 4\n"), plan_frame_id="f1",
        current_frame_id_fn=lambda: "f1",
        cancel_check=lambda: state["cancel"])
    # 正常两条都执行
    assert out["status"] == "executed" and len(boundary.calls) == 2

    boundary2 = FakeBoundary()
    state2 = {"cancel": False}

    class CancelBoundary(FakeBoundary):
        async def __call__(self, action, args, **kwargs):
            r = await super().__call__(action, args, **kwargs)
            state2["cancel"] = True
            return r

    boundary2 = CancelBoundary()
    out = await cua_stream_act(
        boundary2, _cmds("click 1 2\nclick 3 4\n"), plan_frame_id="f1",
        current_frame_id_fn=lambda: "f1", cancel_check=lambda: state2["cancel"])
    assert out["status"] == "cancelled" and len(boundary2.calls) == 1

    boundary3 = FakeBoundary()
    out = await cua_stream_act(boundary3, _cmds('ask "继续吗？"\nclick 1 2\n'),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f1")
    assert out["status"] == "ask" and out["question"] == "继续吗？"
    assert boundary3.calls == []


async def test_stream_done_is_only_candidate_not_task_status():
    from foxclaw.core.task_context import TaskContext, STATUS_IN_PROGRESS
    tc = TaskContext.create("t", "goal")
    boundary = FakeBoundary()
    out = await cua_stream_act(boundary, _cmds("done\n"), plan_frame_id="f1",
                               task_context=tc)
    assert out["candidate_terminal"] == "done"
    assert tc.candidate_terminal == "done" and tc.status == STATUS_IN_PROGRESS


async def test_stream_decider_high_risk_forces_require_confirm():
    boundary = FakeBoundary()
    # 默认 PolicyGate 下这里只验证循环给边界传了 require_confirm
    out = await cua_stream_act(boundary, _cmds('type "password"\n'),
                               plan_frame_id="f1", current_frame_id_fn=lambda: "f1",
                               decider=CuaDecider())
    assert out["status"] == "confirm_required" or out["ok"] is True
    assert boundary.calls[0][2]["require_confirm"] is True
    assert any(t["event"] == "risk" and t["value"] == "high" for t in out["trace"])


async def test_real_boundary_require_confirm_pauses_then_confirmed_replay_executes():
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
            gate, act, action, args, rules=PermissionRules(allow=["desktop:keyboard:type"]),
            confirms=broker, **kwargs)

    planner = CuaPlanner(stream_fn=lambda m: iter(['type "password"\n']))
    out = await cua_stream_act(boundary, planner.commands("t"), plan_frame_id="f1",
                               current_frame_id_fn=lambda: "f1", decider=CuaDecider())
    assert out["status"] == "confirm_required" and executed == []
    pending = out["pending_actions"][0]
    assert pending["confirm_nonce"]
    r = await boundary(pending["action"], pending["args"], confirmed=True,
                       confirm_nonce=pending["confirm_nonce"], session="")
    assert r["ok"] is True
    assert executed == [("keyboard:type", {"text": "password"})]


# ── risk_hint / backend 显式选择 ──

def _png() -> str:
    import base64
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (9, 9, 9)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_backend_engine_explicit_backend_limited_to_registered_and_safe():
    reg = BackendRegistry()
    local = build_backend("local", lambda *a, **k: '[{"action":"scroll","dy":1}]',
                          allow_cloud=False)
    cloud_caller = lambda *a, **k: '[{"action":"click","x":1}]'
    cloud = build_backend("claude-cua", cloud_caller, allow_cloud=True)
    reg.register(local)
    reg.register(cloud)
    eng = BackendEngine(reg, strongest_name="claude-cua")

    p = eng.propose(_png(), "打开设置", backend="local")
    assert p.approved is True and p.source == "local"
    # 未注册/不允许的后端 fail-closed
    p = eng.propose(_png(), "打开设置", backend="gemini-cua")
    assert p.approved is False and "未注册" in p.reason
    # 高危任务不允许显式切到非路由后端
    p = eng.propose(_png(), "打开设置", backend="local", risk_hint="删除文件")
    assert p.approved is False and "高危" in p.reason
    # risk_hint 驱动高危路由 → 最强后端 + force_hitl
    p = eng.propose(_png(), "打开设置", risk_hint="付款")
    assert p.approved is True and p.source == "claude-cua"
    assert "force_hitl=True" in p.reason


class _RecordEngine:
    def __init__(self):
        self.kwargs = None

    def active(self):
        return True

    def propose(self, frame, task, history, risk_hint="", backend=""):
        self.kwargs = {"risk_hint": risk_hint, "backend": backend, "task": task}
        return None


async def test_cua_act_propagates_risk_hint_and_backend():
    eng = _RecordEngine()
    boundary = FakeBoundary()
    out = await cua_act(boundary, eng, "mouse:click", {"x": 1},
                        task_goal="打开设置", risk_hint="删除", backend="local")
    assert eng.kwargs == {"risk_hint": "删除", "backend": "local", "task": "打开设置"}
    assert out["routed"] == "standard"
    # legacy 三参数引擎仍兼容
    class Legacy:
        def active(self): return True
        def propose(self, frame, task, history):
            raise RuntimeError("nope")
    out = await cua_act(FakeBoundary(), Legacy(), "mouse:click", {"x": 1},
                        task_goal="t", risk_hint="x", backend="local")
    assert out["routed"] == "standard"


async def test_cua_api_payload_passes_risk_and_backend(monkeypatch):
    import foxclaw.api as _api
    from foxclaw.api.routes.desktop import CuaActPayload, desktop_cua_act

    calls = []

    class FakeOS:
        async def cua_act(self, action, args, **kw):
            calls.append(kw)
            return {"ok": True, "routed": "standard"}

    monkeypatch.setattr(_api, "os_instance", lambda: FakeOS())
    r = await desktop_cua_act(CuaActPayload(action="mouse:click", args={"x": 1},
                                            task="t", risk="high", backend="local"))
    assert r["ok"] is True
    assert calls[0]["risk_hint"] == "high" and calls[0]["backend"] == "local"
