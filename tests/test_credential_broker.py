"""凭证隔离 G1 回归:Vault / Broker / 审计 / IPC(基准 §12 G1 验收 + T 矩阵子集)。

全部离线:http 用 httpx.MockTransport;IPC 用进程内回环 HTTP 服务器。
基准文档:snowserve 仓库 docs/凭证隔离与受控使用机制开发基准.md(已冻结 v1.0)。
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import httpx
import pytest

from foxclaw.security import (
    CredentialAuditLog,
    CredentialBroker,
    CredentialRequest,
    CredentialVault,
    VaultUnavailable,
    mint_authorization_proof,
)
from foxclaw.security.broker_client import CredentialBrokerClient
from foxclaw.security.broker_service import build_broker

SECRET = "sk-test-secret-123"
PROOF_KEY = bytes(range(32))


class _FakeKeyring:
    def __init__(self):
        self.store = {}

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def get_password(self, service, user):
        return self.store.get((service, user))

    def delete_password(self, service, user):
        self.store.pop((service, user), None)


@pytest.fixture
def fake_kr(monkeypatch):
    from foxclaw.security import vault as vault_mod

    kr = _FakeKeyring()
    monkeypatch.setattr(vault_mod, "_keyring_mod", lambda: kr)
    return kr


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _audit(test_dir) -> CredentialAuditLog:
    return CredentialAuditLog(Path(test_dir) / "credential_audit.jsonl", clock=_Clock())


def _proof(key=PROOF_KEY, now=1000.0, ttl=600.0, **kw) -> str:
    fields = dict(task_id="t1", principal_id="p1", credential_ref="ref1",
                  operation="http", resource="https://api.example.com/v1/x",
                  execution_backend="local")
    fields.update(kw)
    return mint_authorization_proof(key, now=now, ttl=ttl, **fields)


def _req(**kw) -> CredentialRequest:
    base = dict(task_id="t1", principal_id="p1", credential_ref="ref1",
                operation="http", resource="https://api.example.com/v1/x",
                execution_backend="local", authorization_proof=_proof())
    base.update(kw)
    return CredentialRequest(**base)


def _seeded_vault() -> CredentialVault:
    """预置 ref1 → SECRET 的 memory vault(Broker 授权要求 ref 存在)。"""
    v = CredentialVault(backend="memory")
    v.store("ref1", "api_key", SECRET)
    return v


def _broker(audit, vault=None, clock=None, transport=None) -> CredentialBroker:
    return CredentialBroker(vault or _seeded_vault(), audit,
                            PROOF_KEY, clock=clock or _Clock(), transport=transport)


def _echo_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"echo:{request.headers.get('authorization', '')}")
    return httpx.MockTransport(handler)


# ── Vault(基准 §3.2) ─────────────────────────────────────────────────────


class TestVault:
    def test_roundtrip(self, fake_kr):
        v = CredentialVault()
        assert v.exists("ref1") is False
        v.store("ref1", "api_key", SECRET)
        assert v.exists("ref1") is True
        assert v.retrieve("ref1") == SECRET.encode("utf-8")
        assert fake_kr.store[("foxclaw.cred", "ref1")] == SECRET

    def test_fail_closed_without_keyring(self, monkeypatch):
        from foxclaw.security import vault as vault_mod

        monkeypatch.setattr(vault_mod, "_keyring_mod", lambda: None)
        v = CredentialVault()
        with pytest.raises(VaultUnavailable):
            v.store("ref1", "api_key", SECRET)
        with pytest.raises(VaultUnavailable):
            v.retrieve("ref1")

    def test_memory_backend(self):
        v = CredentialVault(backend="memory")
        v.store("ref1", "api_key", SECRET)
        assert v.retrieve("ref1") == SECRET.encode("utf-8")
        v.delete("ref1")
        assert v.exists("ref1") is False

    def test_rejects_bad_ref(self, fake_kr):
        with pytest.raises(ValueError):
            CredentialVault().store("../escape", "api_key", SECRET)


# ── authorize(基准 §4/§5,T10) ───────────────────────────────────────────


class TestAuthorize:
    def test_grant_created_and_bound(self, test_dir):
        b = _broker(_audit(test_dir))
        d = b.authorize(_req())
        assert d["decision"] == "GRANTED"
        g = d["grant"]
        assert g["task_id"] == "t1" and g["principal_id"] == "p1"
        assert g["credential_ref"] == "ref1" and g["status"] == "ACTIVE"
        assert g["operation_scope"] == ["http"]
        assert g["expires_at"] == 1300.0  # min(now+ttl=1300, proof exp=1600)

    def test_missing_proof_denied(self, test_dir):
        assert _broker(_audit(test_dir)).authorize(_req(authorization_proof=""))["decision"] == "DENY"

    def test_forged_proof_denied(self, test_dir):
        b = _broker(_audit(test_dir))
        d = b.authorize(_req(authorization_proof=_proof(key=b"wrong" * 8)))
        assert d["decision"] == "DENY" and "签名不匹配" in d["reason"]

    def test_tampered_field_denied(self, test_dir):
        # 证明为 t1 签发,请求改任务 → 字段不匹配,拒绝(基准 §4.3)
        b = _broker(_audit(test_dir))
        assert b.authorize(_req(task_id="t2"))["decision"] == "DENY"

    def test_expired_proof_denied(self, test_dir):
        b = _broker(_audit(test_dir))
        proof = _proof(now=1000.0, ttl=10.0)
        b._clock = _Clock(2000.0)  # 证明 exp=1010 已过
        assert b.authorize(_req(authorization_proof=proof))["decision"] == "DENY"

    def test_unknown_ref_denied(self, test_dir):
        b = _broker(_audit(test_dir))
        assert b.authorize(_req(credential_ref="nope"))["decision"] == "DENY"

    def test_bad_backend_denied(self, test_dir):
        b = _broker(_audit(test_dir))
        assert b.authorize(_req(execution_backend="nope"))["decision"] == "DENY"

    def test_empty_fields_denied(self, test_dir):
        b = _broker(_audit(test_dir))
        assert b.authorize(_req(task_id=""))["decision"] == "DENY"


# ── execute(基准 §6.1 模式 A,T04-T09) ───────────────────────────────────


def _authorized_grant(test_dir, resource="https://api.example.com/v1/x"):
    b = _broker(_audit(test_dir), transport=_echo_transport())
    d = b.authorize(_req(resource=resource))
    assert d["decision"] == "GRANTED"
    return b, d["grant"]["grant_id"]


def _op(**kw) -> dict:
    base = dict(kind="http", task_id="t1", principal_id="p1", method="GET",
                resource="https://api.example.com/v1/x", auth_scheme="bearer")
    base.update(kw)
    return base


class TestExecute:
    def test_ok_and_secret_never_returned(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        out = b.execute(gid, _op())
        assert out["decision"] == "OK"
        assert "[REDACTED]" in out["body"], "响应回显凭证必须被脱敏"
        assert SECRET not in out["body"], "原始凭证绝不能出现在返回结果里"
        assert "Authorization" not in json.dumps(out)

    def test_op_out_of_scope_denied(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        out = b.execute(gid, _op(kind="shell"))
        assert out["decision"] == "DENY" and "scope" in out["reason"]

    def test_resource_out_of_scope_denied(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        out = b.execute(gid, _op(resource="https://evil.example.com/v1/x"))
        assert out["decision"] == "DENY" and "资源超出 scope" in out["reason"]

    def test_task_mismatch_denied(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        out = b.execute(gid, _op(task_id="t2"))
        assert out["decision"] == "DENY" and "跨任务" in out["reason"]

    def test_principal_mismatch_denied(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        out = b.execute(gid, _op(principal_id="p2"))
        assert out["decision"] == "DENY" and "主体" in out["reason"]

    def test_expired_grant_denied(self, test_dir):
        audit = _audit(test_dir)
        clock = _Clock()
        b = CredentialBroker(_seeded_vault(), audit, PROOF_KEY,
                             clock=clock, transport=_echo_transport())
        gid = b.authorize(_req())["grant"]["grant_id"]
        clock.t = 1300.5  # grant expires_at=1300
        out = b.execute(gid, _op())
        assert out["decision"] == "DENY" and "过期" in out["reason"]

    def test_revoked_grant_denied(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        assert b.revoke(gid)["revoked"] is True
        assert b.execute(gid, _op())["decision"] == "DENY"

    def test_unknown_grant_denied(self, test_dir):
        b, _ = _authorized_grant(test_dir)
        assert b.execute("nope", _op())["decision"] == "DENY"

    def test_revoke_task_denies_all_grants(self, test_dir):
        b, gid1 = _authorized_grant(test_dir)
        r2 = "https://api.example.com/v1/y"
        d = b.authorize(_req(resource=r2, authorization_proof=_proof(resource=r2)))
        assert d["decision"] == "GRANTED"
        gid2 = d["grant"]["grant_id"]
        assert b.revoke_task("t1")["revoked"] == 2
        assert b.execute(gid1, _op())["decision"] == "DENY"
        assert b.execute(gid2, _op(resource="https://api.example.com/v1/y"))["decision"] == "DENY"


# ── 审计(基准 §10) ───────────────────────────────────────────────────────


class TestAudit:
    def test_chain_verifies(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        b.execute(gid, _op())
        b.execute(gid, _op(kind="shell"))  # DENY 也入链
        ok, reason = CredentialAuditLog(Path(test_dir) / "credential_audit.jsonl").verify()
        assert ok, reason

    def test_no_secret_material_in_audit(self, test_dir):
        b, gid = _authorized_grant(test_dir)
        b.execute(gid, _op())
        text = (Path(test_dir) / "credential_audit.jsonl").read_text(encoding="utf-8")
        assert SECRET not in text

    def test_denials_are_recorded(self, test_dir):
        b, _ = _authorized_grant(test_dir)
        b.execute("nope", _op())
        text = (Path(test_dir) / "credential_audit.jsonl").read_text(encoding="utf-8")
        assert "DENIED" in text


# ── 独立进程 + IPC(基准 §8.1) ───────────────────────────────────────────


class _EchoHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"echo:{self.headers.get('Authorization', '')}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestBrokerIPC:
    def test_end_to_end_via_subprocess(self, test_dir):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}/v1/x"
        client = None
        try:
            client = CredentialBrokerClient(data_dir=test_dir, vault_backend="memory")
            client.vault_store("ref1", "api_key", SECRET)
            proof = client.mint_proof(task_id="t1", principal_id="p1", credential_ref="ref1",
                                      operation="http", resource=url, execution_backend="local")
            d = client.authorize(_req(resource=url, authorization_proof=proof))
            assert d["decision"] == "GRANTED"
            gid = d["grant"]["grant_id"]
            out = client.execute(gid, _op(resource=url))
            assert out["decision"] == "OK"
            assert SECRET not in out["body"], "跨进程受控使用同样不得回传凭证"
            client.revoke_task("t1")
            assert client.execute(gid, _op(resource=url))["decision"] == "DENY"
            audit = CredentialAuditLog(Path(test_dir) / "credential_audit.jsonl")
            ok, reason = audit.verify()
            assert ok, reason
        finally:
            if client is not None:
                client.close()
            srv.shutdown()

    def test_session_token_required(self, test_dir):
        """无会话令牌/错误令牌的请求一律拒绝(基准 §8.1 调用主体验证)。"""
        env = dict(os.environ,
                   FOXCLAW_BROKER_SESSION_TOKEN="correct-token",
                   FOXCLAW_BROKER_PROOF_KEY=("ab" * 32),
                   FOXCLAW_CRED_VAULT="memory",
                   FOXCLAW_CRED_AUDIT=str(Path(test_dir) / "audit.jsonl"))
        proc = subprocess.Popen(
            [sys.executable, "-m", "foxclaw.security.broker_service"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1,
            cwd=str(Path(__file__).parent.parent), env=env)
        try:
            def ask(payload):
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            assert ask({"id": 1, "op": "ping"})["ok"] is False  # 缺 session
            assert ask({"id": 2, "op": "ping", "session": "wrong"})["ok"] is False
            assert ask({"id": 3, "op": "ping", "session": "correct-token"})["result"]["pong"] is True
        finally:
            proc.kill()

    def test_startup_fails_without_session_env(self, monkeypatch, test_dir):
        monkeypatch.setenv("FOXCLAW_BROKER_PROOF_KEY", ("ab" * 32))
        monkeypatch.delenv("FOXCLAW_BROKER_SESSION_TOKEN", raising=False)
        monkeypatch.setenv("FOXCLAW_CRED_AUDIT", str(Path(test_dir) / "audit.jsonl"))
        with pytest.raises(RuntimeError):
            build_broker()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
