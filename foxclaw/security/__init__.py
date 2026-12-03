"""Credential isolation: encrypted storage, brokered access and audit logging.

Components:
  vault.py          CredentialVault: encrypted long-term credential storage
  audit.py          CredentialAuditLog: append-only hash-chained audit log
  broker.py         CredentialBroker: authorize / controlled use / revoke, deny by default
  broker_service.py standalone Broker process (stdio JSON-lines with session auth)
  broker_client.py  host-side IPC client (authorization proofs signed on the host)

The Broker runs as a separate process. Agents, tools and workers reach it only
through a controlled client protocol — they cannot retrieve raw credentials.
Keys and tokens are passed to the child process through environment variables
and never enter the agent context.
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
