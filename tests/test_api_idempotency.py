"""请求幂等：/api/task 与 /api/ahs/run 重复提交不重复执行。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["FOXCLAW_SKIP_DOTENV"] = "1"
os.environ.setdefault("FOXCLAW_DATA_DIR", tempfile.mkdtemp(prefix="foxclaw_r4_idem_"))

import pytest
from fastapi.testclient import TestClient

import foxclaw.api as _api
from foxclaw.api import app
from foxclaw.api import _idempotency as _idem
from foxclaw.core.idempotency import IdempotencyGuard


class _FakeScheduler:
    def __init__(self, owner):
        self.owner = owner

    def run(self, fn, **kwargs):
        self.owner.task_calls.append(kwargs)
        return self.owner.task_result


class _FakePipeline:
    def __init__(self):
        self.calls = []
        self.result = SimpleNamespace(
            task="t", route="r", plan=[], composition={}, success=True,
            summary="ok", pending_confirmation=None, is_pending=False)
        self.raises = False

    async def run_async(self, task, **kwargs):
        self.calls.append((task, kwargs))
        if self.raises:
            raise RuntimeError("boom")
        if isinstance(self.result, dict):
            return SimpleNamespace(**self.result)
        return self.result


class _FakeOS:
    def __init__(self):
        self.api_idempotency = IdempotencyGuard(ttl_seconds=120)
        self.task_result = {"answer": "ok"}
        self.task_calls = []
        self.scheduler = _FakeScheduler(self)
        self.ahs_pipeline = _FakePipeline()

    async def run(self, task, agent_id="supervisor", context=None):
        self.task_calls.append({"async": task, "agent_id": agent_id})
        return self.task_result


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("FOXCLAW_GATEWAY", "0")
    monkeypatch.setenv("FOXCLAW_LOOPBACK_BYPASS", "0")
    monkeypatch.setenv("FOXCLAW_ALLOWED_HOSTS", "")
    monkeypatch.delenv("FOXCLAW_API_KEY", raising=False)
    c = TestClient(app)
    yield c
    c.close()


def _install(monkeypatch, fake):
    monkeypatch.setattr(_api, "os_instance", lambda: fake)
    return fake


def _task_body(key=None, task="t", agent_id="supervisor"):
    body = {"task": task, "agent_id": agent_id}
    if key is not None:
        body["idempotency_key"] = key
    return body


def test_task_created_reused_failure_and_bypass(client, monkeypatch):
    fake = _install(monkeypatch, _FakeOS())
    first = client.post("/api/task", json=_task_body("k1")).json()
    assert first["idempotency"] == {"status": "created", "outcome": "success"}
    assert first["answer"] == "ok"

    reused = client.post("/api/task", json=_task_body("k1")).json()
    assert reused["idempotency"] == {"status": "reused", "outcome": "success"}
    assert reused["answer"] == "ok"
    assert len(fake.task_calls) == 1, "重放不得再次执行"

    fake.task_result = {"error": "boom"}
    failed = client.post("/api/task", json=_task_body("k2")).json()
    assert failed["idempotency"] == {"status": "created", "outcome": "failure"}
    failed_again = client.post("/api/task", json=_task_body("k2")).json()
    assert failed_again["idempotency"] == {"status": "reused", "outcome": "failure"}
    assert len(fake.task_calls) == 2

    client.post("/api/task", json=_task_body())
    client.post("/api/task", json=_task_body())
    assert len(fake.task_calls) == 4, "未带 key 保持原有执行语义"


def test_task_conflict_on_parameters_and_subject(client, monkeypatch):
    fake = _install(monkeypatch, _FakeOS())
    client.post("/api/task", json=_task_body("kc", task="a"))
    changed = client.post("/api/task", json=_task_body("kc", task="b"))
    assert changed.status_code == 409
    assert changed.json()["idempotency"]["status"] == "conflict"
    assert len(fake.task_calls) == 1

    monkeypatch.setenv("FOXCLAW_API_KEY", "key-a")
    first = client.post("/api/task", json=_task_body("ks"),
                        headers={"X-API-Key": "key-a"})
    assert first.status_code == 200
    monkeypatch.setenv("FOXCLAW_API_KEY", "key-b")
    other = client.post("/api/task", json=_task_body("ks"),
                        headers={"X-API-Key": "key-b"})
    assert other.status_code == 409
    assert other.json()["idempotency"]["status"] == "conflict"
    assert len(fake.task_calls) == 2


def test_task_in_progress_is_not_retried(client, monkeypatch):
    fake = _install(monkeypatch, _FakeOS())
    from foxclaw.api.routes.task import TaskRequest

    model = TaskRequest(**_task_body("processing"))
    payload = {"target": model.agent_id,
               **model.model_dump(mode="json", exclude={"idempotency_key"})}
    scope_request = SimpleNamespace(
        headers={"X-API-Key": ""},
        client=SimpleNamespace(host="testclient"),
        state=SimpleNamespace())
    reserved = _idem.prepare(fake.api_idempotency, scope_request,
                             "/api/task", "processing", payload)
    meta = dict(reserved.meta)
    meta["state"] = "processing"
    fake.api_idempotency.update_result(
        reserved.lookup_key, {_idem._META: meta})

    resp = client.post("/api/task", json=_task_body("processing"))
    assert resp.status_code == 202
    assert resp.json()["idempotency"]["status"] == "in_progress"
    assert fake.task_calls == []


def test_uncertain_detection_only_reads_structured_status():
    assert _idem._outcome({"answer": "execution_uncertain", "success": True}) == "success"
    assert _idem._outcome({"composition": {"category": "execution_uncertain"},
                           "success": False}) == "uncertain"


def test_ahs_run_created_reused_pending_uncertain_and_failure(client, monkeypatch):
    fake = _install(monkeypatch, _FakeOS())
    base = {"task": "t", "idempotency_key": "a1"}

    first = client.post("/api/ahs/run", json=base).json()
    assert first["idempotency"] == {"status": "created", "outcome": "success"}
    again = client.post("/api/ahs/run", json=base).json()
    assert again["idempotency"] == {"status": "reused", "outcome": "success"}
    assert len(fake.ahs_pipeline.calls) == 1

    fake.ahs_pipeline.result = {
        "task": "t", "route": "r", "plan": [], "composition": {},
        "success": False, "summary": "待确认",
        "pending_confirmation": {"nonce": "n"}, "is_pending": True,
    }
    pending = client.post("/api/ahs/run", json={**base, "idempotency_key": "a2"}).json()
    assert pending["idempotency"] == {"status": "created", "outcome": "pending"}
    pending_again = client.post("/api/ahs/run",
                                json={**base, "idempotency_key": "a2"}).json()
    assert pending_again["idempotency"] == {"status": "reused", "outcome": "pending"}

    fake.ahs_pipeline.result = {
        "task": "t", "route": "r", "plan": [],
        "composition": {"status": "execution_uncertain"},
        "success": False, "summary": "状态未定",
        "pending_confirmation": None, "is_pending": False,
    }
    uncertain = client.post("/api/ahs/run",
                            json={**base, "idempotency_key": "a3"}).json()
    assert uncertain["idempotency"] == {"status": "created", "outcome": "uncertain"}
    uncertain_again = client.post("/api/ahs/run",
                                  json={**base, "idempotency_key": "a3"}).json()
    assert uncertain_again["idempotency"] == {"status": "reused", "outcome": "uncertain"}

    fake.ahs_pipeline.raises = True
    failed = client.post("/api/ahs/run",
                         json={**base, "idempotency_key": "a4"}).json()
    assert failed["idempotency"] == {"status": "created", "outcome": "failure"}
    failed_again = client.post("/api/ahs/run",
                               json={**base, "idempotency_key": "a4"}).json()
    assert failed_again["idempotency"] == {"status": "reused", "outcome": "failure"}
    assert len(fake.ahs_pipeline.calls) == 4
