"""断点续跑:步骤级 checkpoint + 续跑复用已完成步骤。

锁住四件事:
  ① `RestartRecovery.record_step/steps_of` 能按 task 回放步骤,`compact_log` 不会把断点压实掉;
  ② 工具步指纹稳定(同名同参 = 同一步,参数字典序无关),失败/需确认的回注文本不入账;
  ③ `_run_tool_calls` 命中续跑缓存时**不再执行**该步,只执行未完成的步并各自记账;
  ④ 生命周期钩子下移基类后,任何装着 `_recovery` 的 Agent 都会落 start/finish(领域 Agent 不再漏记)。
"""

from __future__ import annotations

import os
import types

import pytest
from fastapi.testclient import TestClient

import foxclaw.api as _api
from foxclaw.agents.base import (
    CognitiveAgent, _count_resumed_hits, _resume_status_of,
)
from foxclaw.agents.mixins import _context, tool_exec
from foxclaw.core.recovery import RestartRecovery
from foxclaw.kernel.spine import EventSpine


class _Rec:
    """鸭子类型替身:只记调用,不做 IO。"""

    def __init__(self, rows=None):
        self.steps: list = []
        self.started: list = []
        self.finished: list = []
        self._rows = rows or []
        self.compacted = False

    def record_step(self, tid, step):
        self.steps.append((tid, step))

    def steps_of(self, tid, limit=200):
        return list(self._rows)

    def task_started(self, **kw):
        self.started.append(kw)

    def task_finished(self, tid, status="done"):
        self.finished.append((tid, status))


def test_record_and_replay_steps(tmp_path) -> None:
    rec = RestartRecovery(str(tmp_path / "recovery.jsonl"), fsync=False)
    rec.record_step("t1", {"kind": "stage", "name": "perceive"})
    rec.record_step("t2", {"kind": "stage", "name": "recall"})
    rec.record_step("t1", {"kind": "tool", "name": "recall_memory", "key": "k", "result": "r"})
    steps = rec.steps_of("t1")
    assert [s["name"] for s in steps] == ["perceive", "recall_memory"]
    assert all("event" not in s and "task_id" not in s for s in steps)
    assert rec.steps_of("nope") == []


def test_compact_log_keeps_steps(tmp_path) -> None:
    rec = RestartRecovery(str(tmp_path / "recovery.jsonl"), fsync=False)
    rec.task_started("t1", "任务一")
    rec.record_step("t1", {"kind": "tool", "name": "recall_memory", "key": "k", "result": "r"})
    rec.task_finished("t1", status="done")
    rec.compact_log(keep_recent_days=7)
    assert len(rec.steps_of("t1")) == 1
    rec.compact_log(keep_recent_days=0)
    assert rec.steps_of("t1") == []


def test_step_key_is_argument_order_insensitive() -> None:
    a = tool_exec._step_key("recall_memory", {"q": "x", "n": 3})
    b = tool_exec._step_key("recall_memory", {"n": 3, "q": "x"})
    assert a == b
    assert a != tool_exec._step_key("recall_memory", {"q": "y", "n": 3})
    assert a != tool_exec._step_key("write_note", {"q": "x", "n": 3})


@pytest.mark.parametrize("text,ok", [
    ("【联网搜索结果】...", True),
    ("【召回的相关记忆】...", True),
    ("(工具 recall_memory 未返回:45s 超时)", False),
    ("(该步需要你确认后才能执行)", False),
    ("(未知工具 foo)", False),
    ("", False),
])
def test_step_ok_rejects_failure_texts(text, ok) -> None:
    assert tool_exec._step_ok(text) is ok


def test_run_tool_calls_reuses_completed_steps(monkeypatch) -> None:
    executed: list = []

    def _fake_batch(agent, calls, states=None):
        executed.extend(calls)
        if states is not None:
            states.extend({"tool": c["name"], "stage": "succeeded"} for c in calls)
        return [f"新结果:{c['name']}" for c in calls]

    monkeypatch.setattr(tool_exec, "_run_tools_batch", _fake_batch)
    rec = _Rec()
    agent = types.SimpleNamespace(_recovery=rec, _session_id="t1")
    done = {"name": "recall_memory", "args": {"q": "天气"}}
    todo = {"name": "recall_memory", "args": {"q": "偏好"}}
    cache = {tool_exec._step_key("recall_memory", {"q": "天气"}):
             {"name": "recall_memory", "result": "【召回的相关记忆】晴"}}
    tok = _context._resume_steps.set(cache)
    try:
        out = tool_exec._run_tool_calls(agent, [done, todo])
    finally:
        _context._resume_steps.reset(tok)

    assert executed == [todo], "已完成的步必须复用结果、绝不重复执行"
    assert "断点续跑" in out[0] and "晴" in out[0]
    assert out[1] == "新结果:recall_memory"
    assert [s[1]["key"] for s in rec.steps] == [tool_exec._step_key("recall_memory", {"q": "偏好"})]


def test_run_tool_calls_skips_recording_failures(monkeypatch) -> None:
    def _timeout_batch(agent, calls, states=None):
        if states is not None:
            states.extend({"tool": c["name"], "stage": "failed"} for c in calls)
        return ["(工具 recall_memory 未返回:45s 超时)"]

    monkeypatch.setattr(tool_exec, "_run_tools_batch", _timeout_batch)
    rec = _Rec()
    agent = types.SimpleNamespace(_recovery=rec, _session_id="t1")
    tool_exec._run_tool_calls(agent, [{"name": "recall_memory", "args": {}}])
    assert rec.steps == [], "失败/超时步不能进 checkpoint(否则续跑会把失败当完成)"


def test_load_resume_cache_filters_bad_steps() -> None:
    rows = [
        {"kind": "stage", "name": "act"},
        {"kind": "tool", "name": "recall_memory", "key": "k1", "result": "ok"},
        {"kind": "tool", "name": "recall_memory", "key": "k2", "result": "x",
         "truncated": True},
        {"kind": "tool", "name": "recall_memory", "key": "k3", "result": "  "},
        {"kind": "tool", "name": "recall_memory", "result": "no-key"},
    ]
    fake = types.SimpleNamespace(_recovery=_Rec(rows))
    assert CognitiveAgent._load_resume_cache(fake, "t1") == {"k1": {"name": "recall_memory",
                                                                  "result": "ok"}}
    assert CognitiveAgent._load_resume_cache(fake, "") == {}
    assert CognitiveAgent._load_resume_cache(types.SimpleNamespace(), "t1") == {}


def test_lifecycle_hooks_record_for_any_agent() -> None:
    rec = _Rec()
    agent = types.SimpleNamespace(_recovery=rec)
    CognitiveAgent._on_session_started(agent, "t1", "跑个任务", {"channel": "cli"})
    CognitiveAgent._on_task_settled(agent, "t1", "done")
    assert rec.started and rec.started[0]["task_id"] == "t1"
    assert rec.started[0]["channel"] == "cli"
    assert rec.finished == [("t1", "done")]

    CognitiveAgent._on_session_started(types.SimpleNamespace(), "t1", "x", {})
    CognitiveAgent._on_task_settled(types.SimpleNamespace(), "t1", "done")
    CognitiveAgent._record_stage(types.SimpleNamespace(), "t1", "recall")


def test_checkpoint_write_failure_is_observable(tmp_path) -> None:
    spine = EventSpine(history_limit=20)
    rec = RestartRecovery(str(tmp_path), spine=spine, fsync=False)
    rec.record_step("t-write-fail", {"kind": "tool", "key": "k", "result": "r"})

    failures = rec.recent_write_failures()
    assert len(failures) == 1
    assert failures[0]["topic"] == "recovery.checkpoint_failed"
    assert failures[0]["payload"]["log_event"] == "step"
    assert failures[0]["payload"]["task_id"] == "t-write-fail"
    events = spine.history("recovery.checkpoint_failed")
    assert len(events) == 1 and events[0]["payload"]["task_id"] == "t-write-fail"


def test_interrupted_snapshot_is_live_and_read_only(tmp_path) -> None:
    log = tmp_path / "task_log.jsonl"
    writer = RestartRecovery(str(log), boot_id="boot-old", fsync=False)
    writer.task_started("t-live", "老任务")
    reader = RestartRecovery(str(log), boot_id="boot-new", fsync=False)

    first = reader.interrupted_snapshot()
    assert [t.task_id for t in first] == ["t-live"]
    raw = log.read_text(encoding="utf-8")
    assert '"event": "interrupted"' not in raw, "只读查询不得追加 interrupted 事件"

    writer.task_finished("t-live", status="done")
    assert reader.interrupted_snapshot() == [], "终态任务必须实时从中断清单消失"


def test_resume_status_labels_and_actual_hits() -> None:
    assert _resume_status_of(False, {}, 0, {}) == "not_requested"
    assert _resume_status_of(True, {}, 0, {}) == "cache_empty"
    assert _resume_status_of(True, {"k": {}}, 0, {}) == "no_hits"
    assert _resume_status_of(True, {"k": {}}, 1, {}) == "success"
    assert _resume_status_of(True, {"k": {}}, 1,
                             {"cache_load_failed": "boom"}) == "failed"
    trace = [{"stage": "executed", "steps": [
        {"verified": "RESUMED"}, {"verified": "verified"},
        {"verified": "RESUMED"},
    ]}]
    assert _count_resumed_hits(trace) == 2


def test_resume_diagnostics_do_not_change_behavior() -> None:
    class _BrokenRecovery:
        def steps_of(self, task_id):
            raise RuntimeError("bad steps")

        def task_state_of(self, task_id):
            raise RuntimeError("bad snapshot")

    agent = types.SimpleNamespace(_recovery=_BrokenRecovery())
    cache_diag: dict = {}
    assert CognitiveAgent._load_resume_cache(agent, "t1", diag=cache_diag) == {}
    assert "cache_load_failed" in cache_diag
    ctx_diag: dict = {}
    tc = CognitiveAgent._task_context_start(
        agent, "new", "任务", None, "t1", diag=ctx_diag)
    assert tc.task_id == "new" and "context_load_failed" in ctx_diag


def test_recovery_status_http_is_live(tmp_path) -> None:
    log = tmp_path / "task_log.jsonl"
    writer = RestartRecovery(str(log), boot_id="boot-old", fsync=False)
    writer.task_started("t-http", "老任务")
    live = RestartRecovery(str(log), boot_id="boot-new", fsync=False)
    fake_os = types.SimpleNamespace(
        recovery=live, interrupted_tasks=[], recovery_plan=None)
    previous = _api.current_os()
    previous_key = os.environ.pop("FOXCLAW_API_KEY", None)
    client = TestClient(_api.app)
    try:
        _api.set_os_instance(fake_os)
        first = client.get("/api/recovery/status")
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["source"] == "live_replay"
        assert "t-http" in [x["task_id"] for x in body["interrupted"]]

        writer.task_finished("t-http", status="done")
        second = client.get("/api/recovery/status")
        assert second.status_code == 200, second.text
        assert "t-http" not in [x["task_id"] for x in second.json()["interrupted"]]
    finally:
        client.close()
        _api.set_os_instance(previous)
        if previous_key is not None:
            os.environ["FOXCLAW_API_KEY"] = previous_key
