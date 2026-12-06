"""CredentialBrokerClient —— 治理宿主侧与 Broker 独立进程的 IPC 客户端。

与 kernel.sentinel_client 同范式(stdio JSON-lines、串行锁、超时 fail-closed),
补上 sentinel 缺的对端认证:宿主生成会话令牌与 HMAC 证明密钥,经环境变量传给
子进程;**授权证明在宿主侧签发**(mint_authorization_proof / mint_proof),
Broker 只验证 —— Agent / Worker 进程拿不到密钥,也就签不出可用证明。

fail-closed:进程不可达/超时/崩溃 → CredentialUnavailable;协议层拒绝
(scope 不匹配、grant 过期等)以 {"decision": "DENY", "reason": ...} 正常返回,
由调用方检查 decision。
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
from pathlib import Path

from .broker import CredentialRequest, mint_authorization_proof


class BrokerUnavailable(RuntimeError):
    """Broker 进程不可达/通信失败(fail-closed)。"""


def _project_root() -> str:
    return str(Path(__file__).resolve().parents[2])


class CredentialBrokerClient:
    def __init__(self, timeout: float = 5.0, cmd=None, data_dir: str | None = None,
                 vault_backend: str | None = None) -> None:
        self._timeout = timeout
        self._lock = threading.Lock()
        self._req_id = 0
        self._session = secrets.token_urlsafe(32)
        self._proof_key = secrets.token_bytes(32)
        self._proc: subprocess.Popen[str] | None = None
        self._spawn(cmd, data_dir, vault_backend)

    def _spawn(self, cmd, data_dir, vault_backend) -> None:
        if cmd is None:
            cmd = [sys.executable, "-m", "foxclaw.security.broker_service"]
        env = dict(os.environ)
        env["FOXCLAW_BROKER_SESSION_TOKEN"] = self._session
        env["FOXCLAW_BROKER_PROOF_KEY"] = self._proof_key.hex()
        if data_dir:
            env["FOXCLAW_CRED_AUDIT"] = str(Path(data_dir) / "credential_audit.jsonl")
        if vault_backend:
            env["FOXCLAW_CRED_VAULT"] = vault_backend
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                errors="replace", bufsize=1, cwd=_project_root(), env=env)
        except Exception as e:
            raise BrokerUnavailable(f"Broker 启动失败: {e}")
        try:
            self._request("ping", {})
        except Exception as e:
            self._kill()
            raise BrokerUnavailable(f"Broker 握手失败: {e}")

    def _kill(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._request("shutdown", {})
            except Exception:
                pass
            try:
                self._proc.terminate()
            except Exception:
                pass

    def _request(self, op: str, payload: dict) -> dict:
        with self._lock:
            self._req_id += 1
            msg = json.dumps({"id": self._req_id, "op": op,
                              "session": self._session, **payload},
                             ensure_ascii=False)
            proc = self._proc
            try:
                if proc is None or proc.stdin is None or proc.stdout is None:
                    raise BrokerUnavailable("Broker 进程未启动")
                proc.stdin.write(msg + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
            except BrokerUnavailable:
                raise
            except Exception as e:
                raise BrokerUnavailable(f"IPC 通信失败: {e}")
            if not line:
                raise BrokerUnavailable("Broker 进程已退出")
            try:
                resp = json.loads(line)
            except Exception:
                raise BrokerUnavailable("Broker 返回非法 JSON")
            if not resp.get("ok"):
                raise BrokerUnavailable(str(resp.get("error") or "unknown error"))
            result = resp.get("result")
            return result if isinstance(result, dict) else {}

    # ── 治理宿主侧接口 ──────────────────────────────────────

    def mint_proof(self, *, task_id: str, principal_id: str, credential_ref: str,
                   operation: str, resource: str, execution_backend: str,
                   ttl: float | None = None, decision_id: str = "") -> str:
        """宿主侧签发授权证明(HMAC)。密钥不出宿主;decision_id 绑定 PolicyGate 裁决。"""
        kwargs: dict = {
            "task_id": task_id, "principal_id": principal_id,
            "credential_ref": credential_ref, "operation": operation,
            "resource": resource, "execution_backend": execution_backend,
            "decision_id": decision_id,
        }
        if ttl is not None:
            kwargs["ttl"] = ttl
        return mint_authorization_proof(self._proof_key, **kwargs)

    def vault_store(self, credential_ref: str, credential_type: str, secret: str) -> None:
        """凭证入库(治理宿主管理操作,Agent 不可达)。失败抛 BrokerUnavailable。"""
        self._request("vault_store", {"credential_ref": credential_ref,
                                      "credential_type": credential_type,
                                      "secret": secret})

    def vault_delete(self, credential_ref: str) -> None:
        self._request("vault_delete", {"credential_ref": credential_ref})

    def authorize(self, request: CredentialRequest | dict) -> dict:
        """返回 {"decision": "GRANTED"/"DENY", ...};协议层拒绝不抛异常。"""
        req = request if isinstance(request, CredentialRequest) else CredentialRequest(**request)
        return self._request("authorize", {
            "task_id": req.task_id,
            "principal_id": req.principal_id,
            "credential_ref": req.credential_ref,
            "operation": req.operation,
            "resource": req.resource,
            "execution_backend": req.execution_backend,
            "authorization_proof": req.authorization_proof,
            "decision_id": req.decision_id,
        })

    def execute(self, grant_id: str, operation: dict) -> dict:
        return self._request("execute", {"grant_id": grant_id, "operation": dict(operation)})

    def revoke(self, grant_id: str) -> dict:
        return self._request("revoke", {"grant_id": grant_id})

    def revoke_task(self, task_id: str) -> dict:
        return self._request("revoke_task", {"task_id": task_id})

    # ── 聊天凭证代理(剩余: 模式 A) ──────────────────────

    @property
    def session_token(self) -> str:
        """Broker 会话令牌(主进程 SDK 用它替代真 key 作代理凭证)。"""
        return self._session

    def chat_proxy_info(self) -> dict:
        """惰性启动 Broker 进程内回环聊天代理,返回 {"port": int}。失败 fail-closed。"""
        return self._request("chat_proxy_info", {})

    def register_chat_upstream(self, credential_ref: str, base_url: str,
                               auth_style: str = "bearer") -> None:
        """登记 ref→upstream(管理面操作);代理只转发已登记 ref,防开放代理。
        auth_style 决定代理向上游注入凭证的头形态(bearer/x-api-key/x-goog-api-key)。"""
        self._request("chat_upstream_set", {"credential_ref": credential_ref,
                                            "base_url": base_url,
                                            "auth_style": auth_style})

    def remove_chat_upstream(self, credential_ref: str) -> None:
        self._request("chat_upstream_del", {"credential_ref": credential_ref})
