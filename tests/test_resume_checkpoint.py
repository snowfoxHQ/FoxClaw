"""断点续跑:步骤级 checkpoint + 续跑复用已完成步骤。

锁住四件事:
  ① `RestartRecovery.record_step/steps_of` 能按 task 回放步骤,`compact_log` 不会把断点压实掉;
  ② 工具步指纹稳定(同名同参 = 同一步,参数字典序无关),失败/需确认的回注文本不入账;
  ③ `_run_tool_calls` 命中续跑缓存时**不再执行**该步,只执行未完成的步并各自记账;
  ④ 生命周期钩子下移基类后,任何装着 `_recovery` 的 Agent 都会落 start/finish(领域 Agent 不再漏记)。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import foxclaw.api as _api
from foxclaw.agents.base import (
    CognitiveAgent, _count_resumed_hits, _resume_status_of,
)
from foxclaw.agents.mixins import _context, tool_exec
from foxclaw.agents.mixins._context import ResumeClaimLostError
from foxclaw.core.recovery import (
    ClaimResult, RestartRecovery, ResumeClaimStore,
)
from foxclaw.kernel.spine import EventSpine


class _Rec:
    """鸭子类型替身:只记调用,不做 IO。"""

    def __init__(self, rows=None):
        self.steps: list = []
        self.started: list = []
        self.finished: list = []
        self._rows = rows or []
        self.compacted = False
        self.events: list = []

    def emit_event(self, topic, payload=None, source=None):
        self.events.append((topic, payload))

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
    assert _resume_status_of(True, {"k": {}}, 0,
                             {"claim_rejected": "busy"}) == "claim_rejected"
    assert _resume_status_of(True, {"k": {}}, 0,
                             {"claim_expired": "lost"}) == "claim_expired"
    assert _resume_status_of(True, {"k": {}}, 0,
                             {"claim_failed": "db"}) == "claim_failed"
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


# ---------- P2-R2:恢复所有权(原子认领 + token 绑定 + 执行期校验) ----------

def _claim_only_agent(rec):
    ns = types.SimpleNamespace(AGENT_ID="base", _recovery=rec)
    ns._emit_recovery_process = lambda topic, payload: (
        CognitiveAgent._emit_recovery_process(ns, topic, payload))
    ns.start_session = lambda **kw: pytest.fail("认领失败不得创建会话")
    ns._on_session_started = lambda *a, **kw: pytest.fail("认领失败不得写任务生命周期")
    return ns


def _core_agent(pipe, settled, recovery):
    from foxclaw.core.task_context import TaskContext
    ns = types.SimpleNamespace()
    ns.AGENT_ID = "base"
    ns.start_session = lambda goal, entities: "sess-r2"
    ns._pinned_session = lambda sid, ctx: sid
    ns._task_entities = lambda task: []
    ns._on_session_started = lambda *a, **kw: None
    ns._prefs_context = lambda: ""
    ns._cognitive_pipeline = lambda: pipe
    ns._record_stage = lambda *a: None
    ns._emit_execution = lambda *a, **kw: None
    ns._maybe_store_preference = lambda t: None
    ns._task_context_start = lambda sid, task, cons, resume_tid="", **kw: (
        TaskContext.create(sid, task, cons))
    ns._save_task_state = lambda sid, tc: None
    ns._on_task_settled = lambda sid, status: settled.append((sid, status))
    ns.thought_chain = types.SimpleNamespace(get_summary=lambda aid: "")
    ns.router = types.SimpleNamespace()
    ns._recovery = recovery
    ns._load_resume_cache = lambda tid, diag=None: {}
    ns._emit_recovery_process = lambda topic, payload: (
        CognitiveAgent._emit_recovery_process(ns, topic, payload))
    ns._check_resume_claim = lambda phase, heartbeat=False: (
        CognitiveAgent._check_resume_claim(ns, phase, heartbeat))
    return ns


def _raise_claim_lost(phase, heartbeat=False):
    raise ResumeClaimLostError("t-lost", f"{phase}: lease invalid")


def test_concurrent_claim_has_single_winner(tmp_path) -> None:
    store = ResumeClaimStore(str(tmp_path / "claims.db"), default_ttl=60.0)
    barrier = threading.Barrier(8)

    def _try(i):
        barrier.wait()
        return store.claim("t-race", f"owner-{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try, range(8)))
    winners = [r for r in results if r.acquired]
    assert len(winners) == 1, "同一 task_id 只能有一个认领成功者"
    token = winners[0].claim.lease_token
    assert len(token) >= 32, "lease_token 必须是安全随机值"
    assert all(r.claim.lease_token == token for r in results
               if not r.acquired and r.claim is not None)
    assert {r.reason for r in results if not r.acquired} == {
        "active_claim_owned_by_other"}


def test_ttl_expiry_reclaim_invalidates_old_token(tmp_path) -> None:
    store = ResumeClaimStore(str(tmp_path / "claims.db"), default_ttl=0.05)
    a = store.claim("t-ttl", "owner-a")
    assert a.acquired and store.verify("t-ttl", a.claim.lease_token)
    time.sleep(0.06)
    assert not store.verify("t-ttl", a.claim.lease_token)
    assert not store.heartbeat("t-ttl", a.claim.lease_token, ttl=60.0)

    b = store.claim("t-ttl", "owner-b", ttl=60.0)
    assert b.acquired and b.claim.lease_token != a.claim.lease_token
    assert not store.verify("t-ttl", a.claim.lease_token)
    assert not store.heartbeat("t-ttl", a.claim.lease_token, ttl=60.0)
    assert not store.release("t-ttl", a.claim.lease_token, "released")
    assert store.verify("t-ttl", b.claim.lease_token), "旧 token 不得影响新 owner"

    claims = store.active_claims()
    assert [c["owner_id"] for c in claims] == ["owner-b"]
    assert all("lease_token" not in c for c in claims)


def test_release_then_reclaim_succeeds(tmp_path) -> None:
    store = ResumeClaimStore(str(tmp_path / "claims.db"), default_ttl=60.0)
    a = store.claim("t-release", "owner-a")
    assert store.release("t-release", a.claim.lease_token, "released")
    assert not store.verify("t-release", a.claim.lease_token)
    b = store.claim("t-release", "owner-b")
    assert b.acquired and b.claim.lease_token != a.claim.lease_token


def test_claim_rejection_is_fail_closed_and_owner_is_unique() -> None:
    rec = _Rec()
    owners: list = []

    def _reject(task_id, owner_id, ttl=None):
        owners.append(owner_id)
        return ClaimResult(False, reason="busy")

    rec.claim_resume = _reject
    agent = _claim_only_agent(rec)
    ctx = {"_resume_task_id": "t-busy"}
    first = asyncio.run(CognitiveAgent._run_task_core(agent, "任务", ctx))
    second = asyncio.run(CognitiveAgent._run_task_core(agent, "任务", ctx))

    assert first["error"] == second["error"] == "resume_claim_rejected"
    assert first["resume_status"] == second["resume_status"] == "claim_rejected"
    assert rec.started == [] and rec.finished == []
    assert len(owners) == 2 and owners[0] != owners[1]
    assert all(o.startswith("base:") and len(o.split(":")[1]) == 16
               for o in owners)
    assert [t for t, _ in rec.events].count(
        "recovery.resume_claim_rejected") == 2


def test_claim_db_failure_fails_closed() -> None:
    rec = _Rec()

    def _boom(task_id, owner_id, ttl=None):
        raise sqlite3.OperationalError("database is locked")

    rec.claim_resume = _boom
    resp = asyncio.run(CognitiveAgent._run_task_core(
        _claim_only_agent(rec), "任务", {"_resume_task_id": "t-db"}))
    assert resp["error"] == "resume_claim_failed"
    assert resp["resume_status"] == "claim_failed"
    assert "OperationalError" in resp["resume_error"]
    assert rec.started == [] and rec.finished == []
    assert "recovery.resume_claim_rejected" in [t for t, _ in rec.events]


def test_tool_batch_aborts_before_execution_when_claim_lost(monkeypatch) -> None:
    executed: list = []

    def _batch(agent, calls, states=None):
        executed.extend(calls)
        return ["新结果"]

    monkeypatch.setattr(tool_exec, "_run_tools_batch", _batch)
    agent = types.SimpleNamespace(_check_resume_claim=_raise_claim_lost)
    call = {"name": "recall_memory", "args": {"q": "x"}}
    cache = {tool_exec._step_key(call["name"], call["args"]):
             {"name": call["name"], "result": "【召回的相关记忆】旧结果"}}
    tok_steps = _context._resume_steps.set(cache)
    tok_claim = _context._resume_claim.set(
        {"task_id": "t-lost", "lease_token": "old", "owner_id": "base:x"})
    try:
        with pytest.raises(ResumeClaimLostError):
            tool_exec._run_tool_calls(agent, [call])
    finally:
        _context._resume_claim.reset(tok_claim)
        _context._resume_steps.reset(tok_steps)
    assert executed == [], "租约失效后不得执行工具,也不得复用缓存兜底"


def test_single_tool_aborts_before_execution_when_claim_lost(monkeypatch) -> None:
    def _never_run(*args, **kwargs):
        pytest.fail("租约失效后实际工具不得被调用")

    monkeypatch.setattr(tool_exec, "_invoke_tool", _never_run)
    agent = types.SimpleNamespace(_check_resume_claim=_raise_claim_lost)
    with pytest.raises(ResumeClaimLostError):
        tool_exec._exec_guarded(agent, "write_note", {"text": "x"})


class _LeaseLostPipe:
    def __init__(self, recovery, task_id, claims):
        self.recovery = recovery
        self.task_id = task_id
        self.claims = claims

    async def run(self, ctx, on_stage=None):
        on_stage("recall", ctx)
        with sqlite3.connect(self.recovery.claim_store.db_path) as conn:
            conn.execute(
                "UPDATE resume_claims SET expires_at=0 "
                "WHERE task_id=? AND lease_token=?",
                (self.task_id, self.claims["a"].lease_token))
        b = self.recovery.claim_resume(self.task_id, "owner-b", ttl=60.0,
                                       subject="local")
        assert b.acquired
        self.claims["b"] = b.claim
        on_stage("act", ctx)
        raise AssertionError("租约失效后必须在 stage 边界中止")


def test_stage_boundary_detects_lease_loss_without_fallback(tmp_path) -> None:
    log = tmp_path / "task.jsonl"
    rec = RestartRecovery(str(log), fsync=False, claim_ttl=60.0)
    tid = "t-expire"
    rec.task_started(tid, "恢复任务", subject="local")
    claims: dict = {}
    original_claim = rec.claim_resume

    def _capture(task_id, owner_id, ttl=None, subject=""):
        result = original_claim(task_id, owner_id, ttl, subject=subject)
        if result.acquired:
            claims.setdefault("a", result.claim)
        return result

    rec.claim_resume = _capture
    settled: list = []
    agent = _core_agent(_LeaseLostPipe(rec, tid, claims), settled, rec)
    resp = asyncio.run(CognitiveAgent._run_task_core(
        agent, "恢复任务", {"_resume_task_id": tid}))

    assert resp["error"] == "resume_claim_expired"
    assert resp["resume_status"] == "claim_expired"
    assert resp["resumed_from"] == tid
    assert resp["task_status"] == "FAILED"
    assert "result" not in resp, "租约失效不得回退为普通新任务"
    assert settled == [("sess-r2", "FAILED")]

    a, b = claims["a"], claims["b"]
    assert not rec.verify_resume_claim(tid, a.lease_token, subject="local")
    assert rec.verify_resume_claim(tid, b.lease_token, subject="local")
    assert not rec.release_resume_claim(tid, a.lease_token, "released",
                                        subject="local")
    assert rec.verify_resume_claim(tid, b.lease_token, subject="local")
    assert "recovery.resume_claim_expired" in [e["topic"]
                                                for e in rec.recent_events()]


def test_recovery_status_http_exposes_claims_without_token(tmp_path) -> None:
    rec = RestartRecovery(str(tmp_path / "task.jsonl"), fsync=False,
                          claim_ttl=60.0)
    claim = rec.claim_resume("t-claim", "owner-a").claim
    fake_os = types.SimpleNamespace(
        recovery=rec, interrupted_tasks=[], recovery_plan=None)
    previous = _api.current_os()
    previous_key = os.environ.pop("FOXCLAW_API_KEY", None)
    client = TestClient(_api.app)
    try:
        _api.set_os_instance(fake_os)
        response = client.get("/api/recovery/status")
        assert response.status_code == 200, response.text
        body = response.json()
        assert [c["task_id"] for c in body["claims"]] == ["t-claim"]
        assert body["claims"][0]["owner_id"] == "owner-a"
        assert all("lease_token" not in c for c in body["claims"])
        assert claim.lease_token not in json.dumps(body)
    finally:
        client.close()
        _api.set_os_instance(previous)
        if previous_key is not None:
            os.environ["FOXCLAW_API_KEY"] = previous_key


# ---------- R4-03:恢复与执行键归属 ----------

def test_resume_rejects_missing_and_cross_subject_task(tmp_path) -> None:
    rec = RestartRecovery(str(tmp_path / "r403.jsonl"), fsync=False)
    rec.task_started("t-a", "主体 A 的任务", subject="key:a")
    rec.task_started("t-legacy", "旧记录无主体")
    missing = asyncio.run(CognitiveAgent._run_task_core(
        _claim_only_agent(rec), "任务",
        {"_resume_task_id": "t-missing", "_request_subject": "key:a"}))
    assert missing["error"] == "resume_task_not_found"
    assert missing["resume_status"] == "not_found"
    cross = asyncio.run(CognitiveAgent._run_task_core(
        _claim_only_agent(rec), "任务",
        {"_resume_task_id": "t-a", "_request_subject": "key:b"}))
    assert cross["error"] == "resume_owner_mismatch"
    assert cross["resume_status"] == "owner_mismatch"
    legacy = asyncio.run(CognitiveAgent._run_task_core(
        _claim_only_agent(rec), "任务",
        {"_resume_task_id": "t-legacy", "_request_subject": "local"}))
    assert legacy["error"] == "resume_owner_mismatch"
    assert rec.active_claims() == []
    assert "recovery.resume_denied" in [e["topic"] for e in rec.recent_events()]


def test_claim_store_binds_subject_for_every_operation(tmp_path) -> None:
    store = ResumeClaimStore(str(tmp_path / "claims.db"), default_ttl=60.0)
    a = store.claim("t-sub", "owner-a", subject="key:a")
    assert a.acquired and a.claim.subject == "key:a"
    assert store.verify("t-sub", a.claim.lease_token, subject="key:a")
    assert not store.verify("t-sub", a.claim.lease_token, subject="key:b")
    assert not store.heartbeat("t-sub", a.claim.lease_token, ttl=60.0,
                              subject="key:b")
    assert not store.release("t-sub", a.claim.lease_token, "released",
                             subject="key:b")
    assert store.release("t-sub", a.claim.lease_token, "released", subject="key:a")
    b = store.claim("t-sub", "owner-b", subject="key:b")
    assert not b.acquired and b.reason == "subject_mismatch"
    assert not store.claim("t-sub", "owner-c", subject="").acquired


def test_step_key_is_scoped_by_task_lineage() -> None:
    k_a = tool_exec._step_key("recall_memory", {"q": "x"}, "t-a")
    k_b = tool_exec._step_key("recall_memory", {"q": "x"}, "t-b")
    assert k_a != k_b
    assert k_a != tool_exec._step_key("recall_memory", {"q": "x"})

    executed: list = []

    def _fake_batch(agent, calls, states=None):
        executed.extend(calls)
        return [f"新结果:{c['name']}" for c in calls]

    old = tool_exec._run_tools_batch
    tool_exec._run_tools_batch = _fake_batch
    call = {"name": "recall_memory", "args": {"q": "x"}}
    cache = {k_a: {"name": "recall_memory", "result": "【召回的相关记忆】A"}}
    tok_steps = _context._resume_steps.set(cache)
    tok_scope = _context._task_scope.set("t-b")
    try:
        agent = types.SimpleNamespace(_recovery=_Rec(), _session_id="t-b")
        agent._check_resume_claim = lambda phase, heartbeat=False: None
        out = tool_exec._run_tool_calls(agent, [call])
        assert executed == [call]
        assert "A" not in out[0]
    finally:
        _context._task_scope.reset(tok_scope)
        _context._resume_steps.reset(tok_steps)
        tool_exec._run_tools_batch = old


def test_forged_and_cross_subject_resume_state_rejected() -> None:
    from foxclaw.skills import SkillRegistry, SkillSpec, SkillAdapter
    from foxclaw.skills.pipeline import (
        attach_resume_binding, compose, plan, verified_resume_task_id,
    )

    calls = {"send": 0}

    def _send(to=""):
        calls["send"] += 1
        return {"sent": to}

    reg = SkillRegistry()
    reg.register(SkillSpec(
        id="create_event", name="创建日程", description="创建日程",
        kind="local", triggers=["创建", "日程"], side_effect="read",
        handler=lambda title="": {"created": title}, params={"title": "str"}))
    reg.register(SkillSpec(
        id="send_email", name="发邮件", description="发邮件",
        kind="local", triggers=["发送", "邮件"], side_effect="send",
        destructive=True, handler=_send, params={"to": "str"}))
    adp = SkillAdapter(reg)
    p = plan("创建日程 然后 发送邮件", reg)
    first = compose(p, reg, adp, confirmed=False, request_subject="key:a")
    assert first.is_pending
    pending = first.pending_confirmation
    assert pending["_resume_binding"]
    assert verified_resume_task_id(pending, "key:a") == pending["task_id"]
    assert verified_resume_task_id(pending, "key:b") == ""
    assert verified_resume_task_id(
        {k: v for k, v in pending.items() if k != "_resume_binding"}, "key:a") == ""

    tampered = {**pending, "args": {"to": "attacker@example.com"}}
    wrong_subject = compose(p, reg, adp, confirmed=True, resume_state=pending,
                            request_subject="key:b")
    assert wrong_subject.is_failed and not wrong_subject.is_pending
    assert "恢复绑定校验失败" in wrong_subject.final_output["error"]
    forged = compose(p, reg, adp, confirmed=True,
                     resume_state={"completed_steps": [], "resume_at": "T1"},
                     request_subject="key:a")
    assert forged.is_failed
    tamper_res = compose(p, reg, adp, confirmed=True, resume_state=tampered,
                         request_subject="key:a")
    assert tamper_res.is_failed
    assert calls["send"] == 0

    signed_other = attach_resume_binding(
        {k: v for k, v in pending.items() if k != "_resume_binding"}, "key:a")
    assert verified_resume_task_id(signed_other, "key:b") == ""
    ok = compose(p, reg, adp, confirmed=True, resume_state=pending,
                 request_subject="key:a")
    assert not ok.is_failed and not ok.is_pending
    assert calls["send"] == 1
