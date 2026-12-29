"""本地密钥存储：优先 OS 凭据库，其次加密文件 Vault，无可还原回退。

保管链取第一个可用项，皆缺则拒绝保管、调用方 fail-closed：keyring 或
AES-256-GCM 加密文件 Vault（部署环境提供 FOXCLAW_CRED_VAULT_KEY 或 keyring 托管主密钥）。
读取兼容历史 base64 `api_key_obf`/明文 `api_key` 并在被用到时迁移；写入侧不产生
base64 密文。命名空间固定为 `SERVICE`，username 即模型名，改名必须走 `rename()`。
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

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


def deobf(text: str) -> str:
    if not text:
        return ""
    try:
        return base64.b64decode(text.encode()).decode()
    except Exception:
        return text


SRC_KEYRING = "keyring"
SRC_FILE_VAULT = "file_vault"
SRC_BASE64 = "base64"
SRC_PLAINTEXT = "plaintext"
LEGACY_SOURCES = frozenset({SRC_BASE64, SRC_PLAINTEXT})


def deobf_with_source(text: str) -> tuple[str, str]:
    """解码历史混淆字段并回报来源。解码失败按明文处理(旧记录可能直接存明文)。"""
    if not text:
        return "", ""
    try:
        decoded = base64.b64decode(text.encode()).decode()
        return decoded, (SRC_BASE64 if decoded != text else SRC_PLAINTEXT)
    except Exception:
        return text, SRC_PLAINTEXT


def load_with_source(name: str, obf_key: str = "") -> tuple[str, str]:
    """与 load() 同一条链,额外回报凭证来源,供 C7 迁移判定。"""
    if name:
        kr = _keyring()
        if kr is not None:
            try:
                got = kr.get_password(SERVICE, name)
                if got:
                    return got, SRC_KEYRING
            except Exception:
                pass
        try:
            got = _file_vault().load_secret("llm", name)
            if got:
                return got, SRC_FILE_VAULT
        except Exception:
            pass
    return deobf_with_source(obf_key)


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
    """取 key:keyring → 加密文件 Vault → 历史 base64/明文(只读兼容)。"""
    return load_with_source(name, obf_key)[0]


def migrate_custom_key(name: str, key: str, source: str, path) -> bool:
    """把命中的历史凭证迁移进安全路径并从配置中剥离可还原字段。

    仅 legacy 来源执行；保管不可用时保留原配置并告警。返回是否完成迁移。
    """
    if source not in LEGACY_SOURCES or not name or not key:
        return False
    if not store(name, key):
        print(f"[Foxclaw] ⚠ 历史凭证未迁移({name}):无可用安全保管路径;"
              f"原配置保留,凭证仍可用。", file=sys.stderr, flush=True)
        return False
    try:
        p = Path(path)
        models = json.loads(p.read_text(encoding="utf-8"))
        changed = False
        for m in models:
            if m.get("name") != name:
                continue
            if m.pop("api_key_obf", None) is not None:
                changed = True
            if m.pop("api_key", None) is not None:
                changed = True
            m["api_key_kr"] = True
        if changed:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
    except Exception as e:
        print(f"[Foxclaw] ⚠ 历史凭证配置剥离失败({name}):{e};"
              f"凭证已入安全存储,原配置保留。", file=sys.stderr, flush=True)
        return False
    print(f"[Foxclaw] ✓ 历史凭证已迁移进安全存储(name={name}, source={source})",
          file=sys.stderr, flush=True)
    return True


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
