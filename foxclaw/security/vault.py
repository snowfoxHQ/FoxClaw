"""CredentialVault —— 长期凭证加密存储(凭证隔离基准 §3.2)。

retrieve() 只允许 CredentialBroker 进程调用;Agent、普通 Tool、Worker 不得
直接读本模块拿凭证(基准 §2.2 安全要求 1/2)。

存储后端(FOXCLAW_CRED_VAULT 选择):
- keyring(默认):Windows 即 DPAPI,凭证交 OS 保管,不以文件形式存在;
- file:加密文件 Vault(security.secret_file)——headless 场景的安全路径,
  AES-256-GCM + 主密钥链(部署注入 FOXCLAW_CRED_VAULT_KEY 或 keyring 托管
  随机主密钥);§8.2 收尾新增,无主密钥来源 → VaultUnavailable(fail-closed);
- memory(FOXCLAW_CRED_VAULT=memory):仅测试/显式声明用,凭证只在进程内存,
  进程退出即消失。

无凭据库且非 memory 后端 → VaultUnavailable(fail-closed)。**不提供 base64 等
可还原回退**:基准 §3.2 禁止可还原密文落盘,本模块宁可拒绝保管也不降级。
"""
from __future__ import annotations

import os

SERVICE = "foxclaw.cred"


class VaultUnavailable(RuntimeError):
    """凭据库不可用(fail-closed):调用方不得降级到明文/可还原存储。"""


def _backend() -> str:
    return (os.environ.get("FOXCLAW_CRED_VAULT") or "keyring").strip().lower()


def _keyring_mod():
    try:
        import keyring
        from keyring.backends.fail import Keyring as _FailBackend

        if isinstance(keyring.get_keyring(), _FailBackend):
            return None
        return keyring
    except Exception:
        return None


def _check_ref(credential_ref: str) -> str:
    ref = (credential_ref or "").strip()
    if not ref or "/" in ref or "\\" in ref or ref.startswith("."):
        raise ValueError(f"非法 credential_ref: {credential_ref!r}")
    return ref


class CredentialVault:
    """credential_ref → secret 的托管存储。接口对齐基准 §3.2。"""

    def __init__(self, backend: str | None = None) -> None:
        self._backend = (backend or _backend()).lower()
        self._mem: dict[str, str] = {}

    def store(self, credential_ref: str, credential_type: str, secret: bytes | str) -> None:
        """存入凭证。credential_type 是审计/管理元数据,不参与还原。"""
        ref = _check_ref(credential_ref)
        if not (credential_type or "").strip():
            raise ValueError("credential_type 为空")
        value = secret.decode("utf-8") if isinstance(secret, bytes) else secret
        if not value:
            raise ValueError("secret 为空")
        self._write(ref, value)

    def retrieve(self, credential_ref: str) -> bytes:
        """取回原始凭证。**仅限 Broker 进程内部**用于注入受控操作。"""
        ref = _check_ref(credential_ref)
        return self._read(ref).encode("utf-8")

    def delete(self, credential_ref: str) -> None:
        ref = _check_ref(credential_ref)
        if self._backend == "memory":
            self._mem.pop(ref, None)
            return
        if self._backend == "file":
            self._require_file().delete_secret("cred", ref)
            return
        kr = self._require_keyring()
        try:
            kr.delete_password(SERVICE, ref)
        except Exception:
            pass  # 删除幂等:不存在也算成功

    def exists(self, credential_ref: str) -> bool:
        try:
            ref = _check_ref(credential_ref)
        except ValueError:
            return False
        try:
            return bool(self._read(ref))
        except Exception:
            return False

    # ── 内部 ────────────────────────────────────────────────────────────

    def _require_keyring(self):
        kr = _keyring_mod()
        if kr is None:
            raise VaultUnavailable("OS 凭据库不可用(fail-closed),拒绝保管凭证")
        return kr

    def _require_file(self):
        from . import secret_file

        if not (os.environ.get("FOXCLAW_CRED_VAULT_KEY", "").strip()
                or secret_file._keyring() is not None):
            raise VaultUnavailable(
                "加密文件 Vault 无主密钥来源:注入 FOXCLAW_CRED_VAULT_KEY"
                "(部署侧保管)或让 OS 凭据库可用(fail-closed)")
        return secret_file

    def _write(self, ref: str, value: str) -> None:
        if self._backend == "memory":
            self._mem[ref] = value
            return
        if self._backend == "file":
            if not self._require_file().store_secret("cred", ref, value):
                raise VaultUnavailable("加密文件 Vault 写入失败(主密钥不可用)")
            return
        self._require_keyring().set_password(SERVICE, ref, value)

    def _read(self, ref: str) -> str:
        if self._backend == "memory":
            return self._mem.get(ref, "")
        if self._backend == "file":
            return self._require_file().load_secret("cred", ref)
        return self._require_keyring().get_password(SERVICE, ref) or ""
