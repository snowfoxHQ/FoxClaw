"""Broker 独立进程(凭证隔离基准 §8.1):stdio JSON-lines,与 kernel.sentinel 同范式。

认证改进(G0 发现 sentinel 的 IPC 无对端认证):父进程生成会话令牌经环境变量
FOXCLAW_BROKER_SESSION_TOKEN 传入,后续每个请求必须携带同一令牌
(hmac.compare_digest 比对),否则一律拒绝 —— 未授权进程或误连管道拿不到任何服务。

启动:python -m foxclaw.security.broker_service
环境变量:
  FOXCLAW_BROKER_SESSION_TOKEN  必填,会话令牌(缺省 → 启动失败,fail-closed)
  FOXCLAW_BROKER_PROOF_KEY      必填,hex 编码的 HMAC 证明密钥(与治理宿主共享)
  FOXCLAW_CRED_VAULT            keyring(默认)| memory(仅测试/显式声明)
  FOXCLAW_CRED_AUDIT            审计 JSONL 路径(默认 <FOXCLAW_DATA_DIR>/credential_audit.jsonl)

父进程退出(stdin 关闭)时自然结束。
"""
from __future__ import annotations

import hmac
import json
import os
import sys
from pathlib import Path

from .audit import CredentialAuditLog
from .broker import BACKENDS, CredentialBroker, CredentialRequest
from .grant_store import FileGrantStore
from .vault import CredentialVault


def _audit_path() -> Path:
    explicit = os.environ.get("FOXCLAW_CRED_AUDIT", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")
    return Path(data_dir) / "credential_audit.jsonl"


def _grant_path() -> Path:
    explicit = os.environ.get("FOXCLAW_CRED_GRANTS", "").strip()
    if explicit:
        return Path(explicit)
    return _audit_path().parent / "credential_grants.json"


def build_broker() -> tuple[CredentialBroker, dict[str, str]]:
    """装配 Broker。缺会话令牌或证明密钥 → 启动失败(基准 §5.2:状态异常默认拒绝)。"""
    session = os.environ.get("FOXCLAW_BROKER_SESSION_TOKEN", "")
    proof_hex = os.environ.get("FOXCLAW_BROKER_PROOF_KEY", "")
    if not session or not proof_hex:
        raise RuntimeError("缺少 FOXCLAW_BROKER_SESSION_TOKEN / FOXCLAW_BROKER_PROOF_KEY")
    vault = CredentialVault()
    audit = CredentialAuditLog(_audit_path())
    broker = CredentialBroker(vault, audit, bytes.fromhex(proof_hex),
                              grant_store=FileGrantStore(_grant_path()))
    return broker, {"session": session}


def _authorized(msg: dict, session: dict[str, str]) -> bool:
    got = str(msg.get("session") or "")
    return bool(got) and hmac.compare_digest(got, session["session"])


# 聊天凭证代理(§6.1 模式 A):Broker 进程内回环 HTTP 代理,惰性启动。
_CHAT_PROXY: dict = {}


def _ensure_chat_proxy(broker: CredentialBroker, session: dict[str, str]):
    if not _CHAT_PROXY.get("proxy"):
        from .chat_proxy import ChatProxy

        proxy = ChatProxy(broker._vault, session["session"])
        proxy.start()
        _CHAT_PROXY["proxy"] = proxy
    return _CHAT_PROXY["proxy"]


def _handle_authorize(msg: dict, broker: CredentialBroker) -> dict:
    req = CredentialRequest(
        task_id=str(msg.get("task_id") or ""),
        principal_id=str(msg.get("principal_id") or ""),
        credential_ref=str(msg.get("credential_ref") or ""),
        operation=str(msg.get("operation") or ""),
        resource=str(msg.get("resource") or ""),
        execution_backend=str(msg.get("execution_backend") or ""),
        authorization_proof=str(msg.get("authorization_proof") or ""),
    )
    decision = broker.authorize(req)
    if decision.get("decision") == "GRANTED":
        backend = (decision.get("grant") or {}).get("execution_backend", "")
        if backend not in BACKENDS:  # 防御:不应发生,状态异常默认拒绝
            return {"decision": "DENY", "reason": "broker 状态异常,默认拒绝"}
    return decision


def serve_stdio() -> None:
    broker, session = build_broker()
    print("[CredBroker] ready", file=sys.stderr, flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            _reply(None, False, "bad json")
            continue
        mid = msg.get("id")
        if not _authorized(msg, session):
            _reply(mid, False, "unauthorized session")
            continue
        op = msg.get("op")
        try:
            if op == "ping":
                result: dict = {"pong": True}
            elif op == "vault_store":
                broker._vault.store(str(msg.get("credential_ref") or ""),
                                    str(msg.get("credential_type") or "generic"),
                                    str(msg.get("secret") or ""))
                result = {"stored": True}
            elif op == "vault_delete":
                broker._vault.delete(str(msg.get("credential_ref") or ""))
                result = {"deleted": True}
            elif op == "authorize":
                result = _handle_authorize(msg, broker)
            elif op == "execute":
                result = broker.execute(str(msg.get("grant_id") or ""),
                                        dict(msg.get("operation") or {}))
            elif op == "revoke":
                result = broker.revoke(str(msg.get("grant_id") or ""))
            elif op == "revoke_task":
                result = broker.revoke_task(str(msg.get("task_id") or ""))
            elif op == "chat_proxy_info":
                result = {"port": _ensure_chat_proxy(broker, session).port}
            elif op == "chat_upstream_set":
                _ensure_chat_proxy(broker, session).register_upstream(
                    str(msg.get("credential_ref") or ""), str(msg.get("base_url") or ""),
                    str(msg.get("auth_style") or "bearer"))
                result = {"registered": True}
            elif op == "chat_upstream_del":
                _ensure_chat_proxy(broker, session).remove_upstream(
                    str(msg.get("credential_ref") or ""))
                result = {"removed": True}
            elif op == "shutdown":
                _reply(mid, True, {"bye": True})
                return
            else:
                result = {"decision": "DENY", "reason": f"unknown op: {op}"}
            _reply(mid, True, result)
        except Exception as e:
            _reply(mid, False, str(e))


def _reply(mid, ok: bool, payload) -> None:
    body: dict = {"id": mid, "ok": ok}
    if ok:
        body["result"] = payload
    else:
        body["error"] = payload
    sys.stdout.write(json.dumps(body, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    serve_stdio()


if __name__ == "__main__":
    main()
