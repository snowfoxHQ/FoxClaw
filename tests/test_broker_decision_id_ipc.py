"""C6: decision_id 贯通 client→IPC→service,恢复 proof 与请求的绑定校验。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from foxclaw.security import (
    CredentialAuditLog, CredentialBroker, CredentialRequest, CredentialVault,
    mint_authorization_proof,
)
from foxclaw.security.broker_client import CredentialBrokerClient
from foxclaw.security.broker_service import _handle_authorize

PROOF_KEY = bytes(range(32))


def _client_capture():
    client = object.__new__(CredentialBrokerClient)
    captured = {}

    def _request(op, payload):
        captured["op"] = op
        captured["payload"] = payload
        return {"decision": "GRANTED"}

    client._request = _request
    return client, captured


def _req(**kwargs):
    base = dict(task_id="t1", principal_id="p1", credential_ref="ref1",
                operation="http", resource="https://api.example.com",
                execution_backend="local", authorization_proof="p")
    base.update(kwargs)
    return CredentialRequest(**base)


def test_client_sends_decision_id():
    client, captured = _client_capture()
    client.authorize(_req(decision_id="d-123"))
    assert captured["op"] == "authorize"
    assert captured["payload"]["decision_id"] == "d-123"


def test_service_restores_decision_id():
    captured = {}

    def _authorize(req):
        captured["req"] = req
        return {"decision": "DENY", "reason": "x"}

    broker = SimpleNamespace(authorize=_authorize)
    _handle_authorize({
        "task_id": "t1", "principal_id": "p1", "credential_ref": "ref1",
        "operation": "http", "resource": "https://api.example.com",
        "execution_backend": "local", "authorization_proof": "p",
        "decision_id": "d-123",
    }, broker)
    assert captured["req"].decision_id == "d-123"


def _broker(tmp_path):
    vault = CredentialVault(backend="memory")
    vault.store("ref1", "api_key", "sk-test")
    audit = CredentialAuditLog(Path(tmp_path) / "audit.jsonl")
    return CredentialBroker(vault, audit, PROOF_KEY, clock=lambda: 1000.0)


def _proof(decision_id):
    return mint_authorization_proof(
        PROOF_KEY, task_id="t1", principal_id="p1", credential_ref="ref1",
        operation="http", resource="https://api.example.com",
        execution_backend="local", decision_id=decision_id,
        now=1000.0, ttl=600.0)


def _msg(decision_id):
    return {"task_id": "t1", "principal_id": "p1", "credential_ref": "ref1",
            "operation": "http", "resource": "https://api.example.com",
            "execution_backend": "local",
            "authorization_proof": _proof(decision_id),
            "decision_id": decision_id}


def test_end_to_end_attached_decision_id_is_granted(tmp_path):
    """修复前 request.decision_id 恒为空,合法 proof 必被误拒。"""
    out = _handle_authorize(_msg("d-123"), _broker(tmp_path))
    assert out["decision"] == "GRANTED"


def test_tampered_decision_id_is_denied(tmp_path):
    msg = _msg("d-123")
    msg["decision_id"] = "d-999"
    out = _handle_authorize(msg, _broker(tmp_path))
    assert out["decision"] == "DENY" and "decision_id" in out["reason"]


def test_empty_decision_id_still_matches_empty_proof(tmp_path):
    out = _handle_authorize(_msg(""), _broker(tmp_path))
    assert out["decision"] == "GRANTED"
