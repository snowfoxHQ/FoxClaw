"""CredentialBroker —— 凭证保管、使用授权与受控访问(凭证隔离基准 §4/§5)。

职责边界(基准 §2.1):PolicyGate 决定是否允许操作;Broker 决定如何安全使用凭证。
Broker 不得自行解释 Agent 意图、不得自行授予操作权限 —— 授权证明
(authorization_proof)必须来自受信任的授权组件。G1 由治理宿主侧 HMAC 签名;
G2 接入 PolicyGate/哨兵前,宿主侧 mint 属 CODE_ONLY(SECURITY_STATUS 不得标
EFFECTIVE)。

默认拒绝(基准 §5.2):证明缺失/伪造/过期/字段不匹配、ref 不存在、操作或资源
超出 scope、Grant 过期/已撤销、任务或主体不匹配、Broker 内部异常 —— 一律 DENY。

execute() 永不返回原始凭证:凭证只在 Broker 进程内注入受控操作;响应体若回显
凭证会被替换为 [REDACTED](基准 §6.1「返回结果不得包含原始凭证」)。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
import uuid
from dataclasses import asdict, dataclass

from .audit import CredentialAuditEvent, CredentialAuditLog
from .vault import CredentialVault

BACKENDS = ("local", "serve")
DEFAULT_TTL = 300.0
PROOF_TTL = 600.0


class CredentialDenied(RuntimeError):
    """授权/使用被拒(fail-closed)。reason 由 Broker 生成,不含凭证材料。"""


def _canonical(fields: dict) -> str:
    return json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def mint_authorization_proof(key: bytes, *, task_id: str, principal_id: str,
                             credential_ref: str, operation: str, resource: str,
                             execution_backend: str, ttl: float = PROOF_TTL,
                             now: float | None = None) -> str:
    """治理宿主侧签发授权证明:HMAC-SHA256 over 规范化请求字段 + exp。

    密钥由治理宿主持有并与 Broker 共享(G1 经受控环境变量传递);G2 接入
    PolicyGate 后由 PolicyGate 侧持有。基准 §4.3:布尔值、Agent 自述或 Tool
    自行生成的授权结果均不可信,不构成本证明。
    """
    fields = {
        "task_id": task_id,
        "principal_id": principal_id,
        "credential_ref": credential_ref,
        "operation": operation,
        "resource": resource,
        "execution_backend": execution_backend,
        "exp": round((now if now is not None else time.time()) + ttl, 3),
    }
    body = _canonical(fields)
    sig = hmac.new(key, body.encode("utf-8"), hashlib.sha256).hexdigest()
    return body + "." + sig


@dataclass
class CredentialRequest:
    """凭证使用请求(基准 §4.3)。authorization_proof 必须来自受信任授权组件。"""

    task_id: str
    principal_id: str
    credential_ref: str
    operation: str
    resource: str
    execution_backend: str
    authorization_proof: str


@dataclass
class CredentialGrant:
    """任务级授权(基准 §5.1):绑定任务/主体/凭证引用/操作与资源范围/有效期。"""

    grant_id: str
    task_id: str
    principal_id: str
    credential_ref: str
    operation_scope: tuple[str, ...]
    resource_scope: tuple[str, ...]
    execution_backend: str
    issued_at: float
    expires_at: float
    status: str

    def public(self) -> dict:
        d = asdict(self)
        d["operation_scope"] = list(self.operation_scope)
        d["resource_scope"] = list(self.resource_scope)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CredentialGrant":
        """持久化记录 → Grant(仅元数据,无凭证材料)。"""
        return cls(
            grant_id=str(d.get("grant_id") or ""),
            task_id=str(d.get("task_id") or ""),
            principal_id=str(d.get("principal_id") or ""),
            credential_ref=str(d.get("credential_ref") or ""),
            operation_scope=tuple(d.get("operation_scope") or ()),
            resource_scope=tuple(d.get("resource_scope") or ()),
            execution_backend=str(d.get("execution_backend") or ""),
            issued_at=float(d.get("issued_at") or 0.0),
            expires_at=float(d.get("expires_at") or 0.0),
            status=str(d.get("status") or "ACTIVE"),
        )


class CredentialBroker:
    """Broker 核心。进程内状态(Grant 表)不对外暴露,grant_id 本身不可用于修改。"""

    def __init__(self, vault: CredentialVault, audit: CredentialAuditLog,
                 proof_key: bytes, *, clock=time.time,
                 default_ttl: float = DEFAULT_TTL, transport=None,
                 grant_store=None) -> None:
        self._vault = vault
        self._audit_log = audit
        self._proof_key = proof_key
        self._clock = clock
        self._default_ttl = default_ttl
        self._transport = transport  # 测试注入 httpx.MockTransport;生产为 None
        self._grant_store = grant_store  # G2-4:重启后旧 Grant 不复活(§5.2)
        self._grants: dict[str, CredentialGrant] = {}
        if self._grant_store is not None:
            self._load_grants()

    # ── 授权(基准 §4.1 authorize) ──────────────────────────────────────

    def authorize(self, request: CredentialRequest) -> dict:
        try:
            grant = self._authorize(request)
        except CredentialDenied as e:
            self._audit_event(request, "", "DENIED", str(e))
            return {"decision": "DENY", "reason": str(e)}
        except Exception as e:  # Broker 状态异常 → 默认拒绝(基准 §5.2)
            self._audit_event(request, "", "DENIED", f"broker_error: {e}")
            return {"decision": "DENY", "reason": "broker 状态异常,默认拒绝"}
        self._audit_event(request, grant.grant_id, "GRANTED", "")
        return {"decision": "GRANTED", "grant": grant.public()}

    def _authorize(self, request: CredentialRequest) -> CredentialGrant:
        self._require_fields(request)
        if request.execution_backend not in BACKENDS:
            raise CredentialDenied(f"非法 execution_backend: {request.execution_backend!r}")
        claims = self._verify_proof(request)
        if not self._vault.exists(request.credential_ref):
            raise CredentialDenied(f"凭证引用不存在: {request.credential_ref!r}")
        now = self._clock()
        grant = CredentialGrant(
            grant_id=uuid.uuid4().hex,
            task_id=request.task_id,
            principal_id=request.principal_id,
            credential_ref=request.credential_ref,
            operation_scope=(request.operation,),
            resource_scope=(request.resource,),
            execution_backend=request.execution_backend,
            issued_at=now,
            expires_at=min(now + self._default_ttl, float(claims["exp"])),
            status="ACTIVE",
        )
        self._grants[grant.grant_id] = grant
        self._persist(grant)
        return grant

    def _verify_proof(self, request: CredentialRequest) -> dict:
        proof = (request.authorization_proof or "").strip()
        if not proof or "." not in proof:
            raise CredentialDenied("授权证明缺失或格式非法(基准 §4.3)")
        body, _, sig = proof.rpartition(".")
        expected = hmac.new(self._proof_key, body.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise CredentialDenied("授权证明签名不匹配(伪造或密钥不符)")
        try:
            claims = json.loads(body)
        except Exception as e:
            raise CredentialDenied(f"授权证明负载非法: {e}")
        for k in ("task_id", "principal_id", "credential_ref", "operation",
                  "resource", "execution_backend", "exp"):
            if k not in claims:
                raise CredentialDenied(f"授权证明缺少字段: {k}")
        for k in ("task_id", "principal_id", "credential_ref", "operation",
                  "resource", "execution_backend"):
            if str(claims[k]) != str(getattr(request, k)):
                raise CredentialDenied(f"授权证明与请求字段不匹配: {k}")
        if float(claims["exp"]) < self._clock():
            raise CredentialDenied("授权证明已过期")
        return claims

    @staticmethod
    def _require_fields(request: CredentialRequest) -> None:
        for k in ("task_id", "principal_id", "credential_ref", "operation", "resource"):
            if not str(getattr(request, k) or "").strip():
                raise CredentialDenied(f"请求字段为空: {k}")

    # ── 受控使用(基准 §4.1 execute) ────────────────────────────────────

    def execute(self, grant_id: str, operation: dict) -> dict:
        try:
            out = self._execute(grant_id, dict(operation or {}))
        except CredentialDenied as e:
            self._audit_by_grant(grant_id, operation, "DENIED", str(e))
            return {"decision": "DENY", "reason": str(e)}
        except Exception as e:
            self._audit_by_grant(grant_id, operation, "DENIED", f"broker_error: {e}")
            return {"decision": "DENY", "reason": "broker 状态异常,默认拒绝"}
        self._audit_by_grant(grant_id, operation, "USED", "")
        return out

    def _execute(self, grant_id: str, op: dict) -> dict:
        grant = self._grants.get(grant_id or "")
        if grant is None:
            raise CredentialDenied("grant 不存在")
        if str(op.get("task_id") or "") != grant.task_id:
            raise CredentialDenied("任务与 grant 绑定不匹配(跨任务使用)")
        if str(op.get("principal_id") or "") != grant.principal_id:
            raise CredentialDenied("主体与 grant 绑定不匹配")
        if grant.status != "ACTIVE":
            raise CredentialDenied(f"grant 状态不可用: {grant.status}")
        if self._clock() > grant.expires_at:
            grant.status = "EXPIRED"
            self._persist(grant)
            raise CredentialDenied("grant 已过期")
        kind = str(op.get("kind") or "")
        if kind not in grant.operation_scope:
            raise CredentialDenied(f"操作超出 scope: {kind!r}")
        resource = str(op.get("resource") or "")
        if not self._resource_allowed(grant.resource_scope, resource):
            raise CredentialDenied(f"资源超出 scope: {resource!r}")
        if kind != "http":
            raise CredentialDenied(f"未知操作类型: {kind!r}")
        return self._execute_http(grant, op, resource)

    @staticmethod
    def _resource_allowed(resource_scope: tuple[str, ...], resource: str) -> bool:
        resource = (resource or "").strip()
        for scope in resource_scope:
            prefix = str(scope).strip().rstrip("*")
            if prefix and resource.startswith(prefix):
                return True
        return False

    def _execute_http(self, grant: CredentialGrant, op: dict, resource: str) -> dict:
        from .broker_http import execute_http

        return execute_http(self._vault, grant, op, resource, transport=self._transport)

    # ── 撤销(基准 §4.1 revoke / revoke_task) ──────────────────────────

    def revoke(self, grant_id: str) -> dict:
        grant = self._grants.get(grant_id or "")
        if grant is None or grant.status != "ACTIVE":
            return {"revoked": False}
        grant.status = "REVOKED"
        self._persist(grant)
        self._audit_by_grant(grant_id, {}, "REVOKED", "")
        return {"revoked": True}

    def revoke_task(self, task_id: str) -> dict:
        """任务终止:撤销该任务全部有效 Grant(基准 §5.2 规则 10)。"""
        count = 0
        for grant in list(self._grants.values()):
            if grant.task_id == task_id and grant.status == "ACTIVE":
                grant.status = "REVOKED"
                self._persist(grant)
                self._audit_by_grant(grant.grant_id, {}, "REVOKED", "")
                count += 1
        return {"revoked": count}

    # ── Grant 持久化(G2-4):只存授权元数据,重启后过期/已撤销不复活 ──────

    def _load_grants(self) -> None:
        now = self._clock()
        for d in self._grant_store.load_all():
            try:
                grant = CredentialGrant.from_dict(d)
            except Exception:
                continue
            if not grant.grant_id:
                continue
            if grant.status == "ACTIVE" and grant.expires_at and grant.expires_at < now:
                grant.status = "EXPIRED"
                self._persist(grant)
            self._grants[grant.grant_id] = grant

    def _persist(self, grant: CredentialGrant) -> None:
        if self._grant_store is None:
            return
        try:
            self._grant_store.save(grant.public())
        except Exception as e:
            print(f"[CredBroker] ⚠ Grant 持久化失败: {e}", file=sys.stderr, flush=True)

    # ── 审计(基准 §10;事件只含元数据,绝不含凭证材料) ─────────────────

    def _audit_event(self, request: CredentialRequest, grant_id: str,
                     decision: str, reason: str) -> None:
        self._audit(CredentialAuditEvent(
            event_id=uuid.uuid4().hex, timestamp=0,
            task_id=request.task_id, principal_id=request.principal_id,
            credential_ref=request.credential_ref, grant_id=grant_id,
            operation=request.operation, resource=request.resource,
            execution_backend=request.execution_backend,
            decision=decision, reason=reason,
        ))

    def _audit_by_grant(self, grant_id: str, operation: dict,
                        decision: str, reason: str) -> None:
        grant = self._grants.get(grant_id or "")
        if grant is None:
            self._audit(CredentialAuditEvent(
                event_id=uuid.uuid4().hex, timestamp=0, task_id="", principal_id="",
                credential_ref="", grant_id=grant_id,
                operation=str(operation.get("kind") or ""),
                resource=str(operation.get("resource") or ""),
                execution_backend="", decision=decision, reason=reason,
            ))
            return
        self._audit(CredentialAuditEvent(
            event_id=uuid.uuid4().hex, timestamp=0,
            task_id=grant.task_id, principal_id=grant.principal_id,
            credential_ref=grant.credential_ref, grant_id=grant_id,
            operation=str(operation.get("kind") or (grant.operation_scope[0] if grant.operation_scope else "")),
            resource=str(operation.get("resource") or ""),
            execution_backend=grant.execution_backend,
            decision=decision, reason=reason,
        ))

    def _audit(self, event: CredentialAuditEvent) -> None:
        try:
            self._audit_log.append(event)
        except Exception as e:
            print(f"[CredBroker] ⚠ 审计异常: {e}", file=sys.stderr, flush=True)
