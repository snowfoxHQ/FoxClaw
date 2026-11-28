"""CredentialGrant —— 任务级授权记录(凭证隔离基准 §5.1)。

绑定 {task, principal, credential_ref, 操作范围, 资源范围, 有效期, 状态};
只含授权元数据,绝无凭证材料,持久化(FileGrantStore)即持久化本结构的 public()。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class CredentialGrant:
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
