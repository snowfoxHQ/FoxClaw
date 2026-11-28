"""凭证隔离安全组件(凭证隔离基准 §3/§4/§5 的 G1 实现)。

模块分工:
  vault.py          CredentialVault:长期凭证加密存储(仅 Broker 进程内使用)
  audit.py          CredentialAuditLog:追加写哈希链审计(基准 §10)
  broker.py         CredentialBroker:授权/受控使用/撤销,默认拒绝(基准 §4/§5)
  broker_service.py 独立 Broker 进程(stdio JSON-lines,带会话认证)
  broker_client.py  治理宿主侧 IPC 客户端(证明在宿主侧签发)

进程边界(基准 §8.1):Broker 独立进程;Agent / 普通 Tool / Worker 只能经
BrokerClient 走受控协议,拿不到 CredentialVault 的 retrieve() 能力,更拿不到
原始凭证。密钥与令牌经父进程环境变量传入子进程,不经 Agent 上下文。
"""
from .audit import CredentialAuditEvent, CredentialAuditLog
from .broker import (
    BACKENDS,
    CredentialBroker,
    CredentialDenied,
    CredentialRequest,
    mint_authorization_proof,
)
from .broker_client import BrokerUnavailable, CredentialBrokerClient
from .grant import CredentialGrant
from .grant_store import FileGrantStore
from .vault import CredentialVault, VaultUnavailable

__all__ = [
    "BACKENDS",
    "BrokerUnavailable",
    "CredentialAuditEvent",
    "CredentialAuditLog",
    "CredentialBroker",
    "CredentialBrokerClient",
    "CredentialDenied",
    "CredentialGrant",
    "CredentialRequest",
    "CredentialVault",
    "FileGrantStore",
    "VaultUnavailable",
    "mint_authorization_proof",
]
