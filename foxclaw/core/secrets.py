"""本地密钥存储:OS 凭据库 → 加密文件 Vault,一律安全路径,无可还原回退。

为什么值得单独一层:自定义模型的 API key 之前只做 base64 落到
`custom_models.json`。base64 是**编码**不是加密 —— 任何读到该文件的人
(含备份、网盘同步、误提交)一行 python 就能还原成明文。

保管链(取第一个可用,皆缺 → 拒绝保管,调用方 fail-closed):
- keyring:Windows DPAPI / macOS Keychain / Linux Secret Service,密钥交
  OS 保管,不以文件形式存在;
- 加密文件 Vault(security.secret_file):headless 场景的安全路径 ——
  AES-256-GCM + 主密钥链(部署注入 FOXCLAW_CRED_VAULT_KEY,或 keyring
  托管随机主密钥)。headless 无凭据库时需注入主密钥,否则拒存(503)。

读取侧兼容历史 `api_key_obf`(base64)记录:旧密文照常解出,下次保存
即迁移进安全路径;**写入侧不再产生任何 base64 密文**(迁移阀门
FOXCLAW_ALLOW_OBF_SECRETS 已随加密文件 Vault 落地删除,2026-11-29)。

命名空间:`SERVICE` 固定,username = 模型名。改名必须调 `rename()`,
否则 `load(新名)` 取不到,key 会静默丢失。
"""

from __future__ import annotations

import base64
import os

SERVICE = "foxclaw.llm"

_kr_cache = None
_kr_probed = False


def _keyring():
    """取得可用的 keyring 模块;无可用后端返回 None。"""
    global _kr_cache, _kr_probed
    if _kr_probed:
        return _kr_cache
    _kr_probed = True
    try:
        import keyring
        from keyring.backends.fail import Keyring as _FailBackend
        if isinstance(keyring.get_keyring(), _FailBackend):
            _kr_cache = None
        else:
            _kr_cache = keyring
    except Exception:
        _kr_cache = None
    return _kr_cache


def available() -> bool:
    """是否有可用的安全保管路径(keyring 或加密文件 Vault)。"""
    return _keyring() is not None or _file_vault_available()


def status() -> dict:
    """保管链自检:系统主动告诉用户凭证会存哪、缺什么,而不是靠读文档数变量。

    与 store() 的取链顺序一致(keyring → 加密文件 Vault)。返回:
    - backend: "keyring" | "file_vault" | "none"
    - ok:      none 之外为 True(none = 保存凭证将被拒绝)
    - hint:    backend 缺失时的行动指引,否则空串
    """
    if _keyring() is not None:
        return {"backend": "keyring", "ok": True, "hint": ""}
    if _file_vault_available():
        return {"backend": "file_vault", "ok": True,
                "hint": ""}
    return {"backend": "none", "ok": False, "hint":
            "无可用凭证保管路径:保存 API key/MCP headers 将被拒绝(503)。"
            "桌面环境安装/启用 OS 凭据库,或 headless 注入 FOXCLAW_CRED_VAULT_KEY 后重启。"}


def startup_banner() -> str:
    """启动日志一行:凭证存哪/缺什么。让系统主动说,用户不用数配置变量。"""
    st = status()
    if st["backend"] == "keyring":
        return "[Foxclaw API] ✓ 凭证保管链: OS 凭据库(key 安全存储,无需额外配置)"
    if st["backend"] == "file_vault":
        return "[Foxclaw API] ✓ 凭证保管链: 加密文件 Vault(主密钥已注入)"
    return f"[Foxclaw API] ⚠ {st['hint']}"


def _file_vault():
    from ..security import secret_file

    return secret_file


def _file_vault_available() -> bool:
    try:
        return _file_vault()._keyring() is not None \
            or bool(os.environ.get("FOXCLAW_CRED_VAULT_KEY", "").strip())
    except Exception:
        return False


def reset_probe() -> None:
    """清掉后端探测缓存(测试里替换 keyring 后需要重探)。"""
    global _kr_cache, _kr_probed
    _kr_cache = None
    _kr_probed = False


def obf(text: str) -> str:
    """base64 混淆:只防 grep,不提供任何机密性。"""
    if not text:
        return ""
    return base64.b64encode(text.encode()).decode()


def deobf(text: str) -> str:
    if not text:
        return ""
    try:
        return base64.b64decode(text.encode()).decode()
    except Exception:
        return text


def store(name: str, key: str) -> bool:
    """把 key 交给安全保管(keyring → 加密文件 Vault)。True = 已接管,
    调用方不得再落盘任何可还原形式。两者皆不可用 → False,由调用方
    fail-closed(不再有 base64 回退)。"""
    if not name or not key:
        return False
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE, name, key)
            return True
        except Exception:
            pass
    try:
        return _file_vault().store_secret("llm", name, key)
    except Exception:
        return False


def load(name: str, obf_key: str = "") -> str:
    """取 key:keyring → 加密文件 Vault → 历史 base64 记录(只读兼容)。"""
    if name:
        kr = _keyring()
        if kr is not None:
            try:
                got = kr.get_password(SERVICE, name)
                if got:
                    return got
            except Exception:
                pass
        try:
            got = _file_vault().load_secret("llm", name)
            if got:
                return got
        except Exception:
            pass
    return deobf(obf_key)


def delete(name: str) -> None:
    if not name:
        return
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, name)
        except Exception:
            pass
    try:
        _file_vault().delete_secret("llm", name)
    except Exception:
        pass


def rename(old: str, new: str) -> bool:
    """改名时搬迁凭据(覆盖 keyring 与文件 Vault 两种保管)。True = 已搬。"""
    if not old or not new or old == new:
        return False
    key = load(old)
    if not key:
        return False
    if store(new, key):
        delete(old)
        return True
    return False
