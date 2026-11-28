"""加密文件 Vault —— headless 真安全存储路径(凭证隔离基准 §8.2 收尾)。

为什么存在:keyring 覆盖桌面 OS(Windows DPAPI / macOS Keychain / Linux
Secret Service),裸 headless Linux(无 D-Bus/桌面会话)没有可用后端 ——
这是迁移期阀门 ``FOXCLAW_ALLOW_OBF_SECRETS`` 曾存在的唯一理由。本模块
把「base64 混淆落盘」替换为「AES-256-GCM 加密落盘」,使阀门可被删除,
基准 §3.2「不得可还原密文落盘」自此无例外条款。

主密钥链(取第一个可用;两者皆缺 → fail-closed 拒绝保管,不降级):
1. ``FOXCLAW_CRED_VAULT_KEY``(hex,16/24/32 字节)—— 部署侧注入
   (systemd LoadCredentialEncrypted / KMS / 保密管理器)。约定:该密钥
   必须来自 vault 文件所在盘/权限域之外,由部署体系保管,foxclaw 只消费;
2. keyring 托管随机主密钥(桌面 OS:首次使用自动生成 32B 随机数,存
   ``foxclaw.vault`` / ``master:<namespace>``,由 DPAPI/Keychain 保管)。

威胁模型:防备份/网盘同步/误提交带走密文(密文无主密钥不可还原);
不防与 foxclaw 同权限域的进程读内存(那是 Broker/Grant 层的职责)。
"""
from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path

SERVICE = "foxclaw.vault"
_KEY_ENV = "FOXCLAW_CRED_VAULT_KEY"
_FILE_ENV = "FOXCLAW_CRED_VAULT_FILE"
_ALLOWED_KEY_SIZES = (16, 24, 32)


class VaultKeyError(ValueError):
    """主密钥配置非法(fail-closed,调用方不得降级)。"""


_kr_cache = None
_kr_probed = False
_kr_lock = threading.Lock()


def reset_probe() -> None:
    """清后端探测缓存(测试替换 keyring 后需重探)。"""
    global _kr_cache, _kr_probed
    with _kr_lock:
        _kr_cache = None
        _kr_probed = False


def _keyring():
    global _kr_cache, _kr_probed
    with _kr_lock:
        if _kr_probed:
            return _kr_cache
        _kr_probed = True
        try:
            import keyring
            from keyring.backends.fail import Keyring as _FailBackend

            _kr_cache = None if isinstance(keyring.get_keyring(), _FailBackend) else keyring
        except Exception:
            _kr_cache = None
        return _kr_cache


def _master_key(namespace: str) -> bytes | None:
    """主密钥链:env 注入 > keyring 托管随机密钥。无来源 → None。"""
    hex_key = os.environ.get(_KEY_ENV, "").strip()
    if hex_key:
        try:
            raw = bytes.fromhex(hex_key)
        except ValueError as e:
            raise VaultKeyError(f"{_KEY_ENV} 不是合法 hex: {e}") from e
        if len(raw) not in _ALLOWED_KEY_SIZES:
            raise VaultKeyError(
                f"{_KEY_ENV} 长度须为 16/24/32 字节,当前 {len(raw)}")
        return raw
    kr = _keyring()
    if kr is None:
        return None
    name = f"master:{namespace}"
    try:
        got = kr.get_password(SERVICE, name)
        if got:
            return bytes.fromhex(got)
        raw = os.urandom(32)
        kr.set_password(SERVICE, name, raw.hex())
        return raw
    except Exception:
        return None


def _vault_path(namespace: str) -> Path:
    explicit = os.environ.get(_FILE_ENV, "").strip()
    if explicit:
        return Path(explicit)
    data_dir = os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")
    return Path(data_dir) / f"credential_vault_{namespace}.bin"


def _key(namespace: str) -> bytes:
    master = _master_key(namespace)
    if master is None:
        raise VaultKeyError("无可用主密钥来源(未注入 FOXCLAW_CRED_VAULT_KEY "
                            "且 OS 凭据库不可用),拒绝保管凭证")
    return master


def _aad(namespace: str, ref: str) -> bytes:
    """AAD 绑定命名空间与条目:跨条目换绑密文会被 GCM 校验拒绝。"""
    return f"{namespace}:{ref}".encode()


def _load_file(path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_file(path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)  # POSIX 收紧;Windows 上为无害 no-op
    except Exception:
        pass


def store_secret(namespace: str, ref: str, value: str) -> bool:
    """加密写入。True = 已接管(调用方不得再落盘任何可还原形式)。"""
    if not (namespace and ref and value):
        return False
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = _key(namespace)
        nonce = os.urandom(12)
        ct = AESGCM(key).encrypt(nonce, value.encode("utf-8"),
                                 _aad(namespace, ref))
    except Exception:
        return False
    path = _vault_path(namespace)
    data = _load_file(path)
    data[ref] = base64.b64encode(nonce + ct).decode("ascii")
    try:
        _save_file(path, data)
    except Exception:
        return False
    return True


def load_secret(namespace: str, ref: str) -> str:
    """读取;不存在/校验失败 → 空串(不抛)。"""
    path = _vault_path(namespace)
    payload = _load_file(path).get(ref, "")
    if not payload:
        return ""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = base64.b64decode(payload)
        key = _key(namespace)
        return AESGCM(key).decrypt(raw[:12], raw[12:], _aad(namespace, ref)).decode("utf-8")
    except Exception:
        return ""


def delete_secret(namespace: str, ref: str) -> None:
    path = _vault_path(namespace)
    data = _load_file(path)
    if ref in data:
        data.pop(ref, None)
        try:
            _save_file(path, data)
        except Exception:
            pass
