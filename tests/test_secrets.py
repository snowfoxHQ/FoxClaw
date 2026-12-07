"""本地密钥存储:keyring → 加密文件 Vault 保管链、改名/删除不留孤儿。

不碰真 OS 凭据库(测试机器上可能没有后端,也可能有用户真实数据):
fake 替换 `secrets._keyring`;同时中和加密文件 Vault 的 keyring 探测
(否则开发机上会往真实凭据库写主密钥)与 env 主密钥。
"""

import base64
import json
from pathlib import Path

import pytest

from foxclaw.core import secrets


def _legacy_obf(text: str) -> str:
    """构造历史 base64 记录;生产写入侧已不再产生这种格式。"""
    return base64.b64encode(text.encode()).decode()


class _FakeKeyring:
    def __init__(self):
        self.store = {}

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def get_password(self, service, user):
        return self.store.get((service, user))

    def delete_password(self, service, user):
        if (service, user) not in self.store:
            raise KeyError(user)
        del self.store[(service, user)]


def _neutralize_file_vault(monkeypatch):
    """加密文件 Vault 无来源(env 清空 + keyring 探测置 None)→ fail-closed。"""
    from foxclaw.security import secret_file

    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    monkeypatch.delenv("FOXCLAW_CRED_VAULT_KEY", raising=False)


@pytest.fixture
def fake_kr(monkeypatch):
    kr = _FakeKeyring()
    monkeypatch.setattr(secrets, "_keyring", lambda: kr)
    _neutralize_file_vault(monkeypatch)
    return kr


@pytest.fixture
def no_kr(monkeypatch):
    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    _neutralize_file_vault(monkeypatch)


@pytest.fixture
def file_vault(monkeypatch, tmp_path):
    """启用加密文件 Vault:注入测试主密钥 + vault 指向临时文件,OS 凭据库不可用。"""
    from foxclaw.security import secret_file

    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_KEY", "ab" * 32)
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_FILE", str(tmp_path / "vault_llm.bin"))
    return tmp_path


def test_store_takes_over_when_keyring_available(fake_kr):
    assert secrets.store("m1", "sk-abc") is True
    assert fake_kr.store[(secrets.SERVICE, "m1")] == "sk-abc"


def test_store_reports_failure_without_keyring(no_kr):
    assert secrets.store("m1", "sk-abc") is False


def test_load_prefers_keyring_over_legacy_ciphertext(fake_kr):
    fake_kr.store[(secrets.SERVICE, "m1")] = "sk-new"
    assert secrets.load("m1", _legacy_obf("sk-old")) == "sk-new"


def test_load_falls_back_to_legacy_ciphertext(no_kr):
    assert secrets.load("m1", _legacy_obf("sk-old")) == "sk-old"


def test_load_returns_empty_when_nothing_stored(no_kr):
    assert secrets.load("m1") == ""


def test_rename_moves_credential(fake_kr):
    """改名不搬迁 → load(新名) 取不到,key 静默丢失。"""
    secrets.store("old", "sk-abc")
    assert secrets.rename("old", "new") is True
    assert secrets.load("new") == "sk-abc"
    assert fake_kr.get_password(secrets.SERVICE, "old") is None


def test_rename_without_source_is_noop(fake_kr):
    assert secrets.rename("missing", "new") is False


def test_delete_is_idempotent(fake_kr):
    secrets.store("m1", "sk-abc")
    secrets.delete("m1")
    secrets.delete("m1")
    assert secrets.load("m1") == ""


def test_delete_without_keyring_does_not_raise(no_kr):
    secrets.delete("m1")


def test_save_key_keeps_only_marker_when_keyring_available(fake_kr):
    """有 OS 凭据库时,JSON 里不能再有任何可还原的密文。"""
    from foxclaw.api.routes.llm_admin import _save_key

    fields = _save_key("m1", "  sk-abc  ")
    assert fields == {"api_key_kr": True, "api_key_obf": ""}
    assert fake_kr.store[(secrets.SERVICE, "m1")] == "sk-abc"


def test_save_key_uses_file_vault_when_key_provisioned(file_vault):
    """:headless 注入 FOXCLAW_CRED_VAULT_KEY → 加密文件 Vault 接管,
    JSON 只留标记;vault 文件不含明文。"""
    from foxclaw.api.routes.llm_admin import _save_key

    fields = _save_key("m1", "sk-abc")
    assert fields == {"api_key_kr": True, "api_key_obf": ""}
    assert secrets.load("m1") == "sk-abc"
    vault_file = file_vault / "vault_llm.bin"
    assert vault_file.exists()
    assert "sk-abc" not in vault_file.read_text(encoding="utf-8"), \
        "加密文件 Vault 不得含明文凭证"


def test_save_key_fails_closed_without_storage(no_kr):
    """keyring 与加密文件 Vault 均不可用 → 拒绝保存,不产生可还原密文。"""
    from fastapi import HTTPException

    from foxclaw.api.routes.llm_admin import _save_key

    with pytest.raises(HTTPException):
        _save_key("m1", "sk-abc")


# ── McpStore:headers 凭证保管(凭证隔离基准 L-3) ─────────────────────────


class TestMcpStoreHeaderStash:
    """回退路径(无守门人)下,headers 凭证优先进 keyring,JSON 不持有可还原凭证。"""

    SERVER = {"id": "srv1", "name": "demo", "url": "http://x/sse",
              "headers": {"Authorization": "Bearer tok"}}

    def _store(self, data_dir):
        from foxclaw.skills.mcp_store import McpStore

        return McpStore(data_dir)

    def _json(self, data_dir):
        return json.loads((Path(data_dir) / "mcp_servers.json").read_text(encoding="utf-8"))

    def test_headers_never_stashed_and_load_never_restores(self, fake_kr, test_dir):
        """C2: headers 既不写 keyring,也不在 load 时解密回主进程。"""
        store = self._store(test_dir)
        store.save([dict(self.SERVER)])

        entry = self._json(test_dir)["servers"][0]
        assert "headers" not in entry and "headers_kr" not in entry
        assert not any(k[1] == "mcp:srv1" for k in fake_kr.store)
        assert "headers" not in store.load()[0]

    def test_no_keyring_default_drops_headers(self, no_kr, test_dir):
        store = self._store(test_dir)
        store.save([dict(self.SERVER)])

        entry = self._json(test_dir)["servers"][0]
        assert "headers" not in entry and "headers_kr" not in entry
        assert store.load()[0].get("headers") is None

    def test_headers_not_stashed_even_with_file_vault(self, file_vault, test_dir):
        """C2: 有加密 Vault 也不往里塞 MCP headers(守门人侧才持有)。"""
        store = self._store(test_dir)
        store.save([dict(self.SERVER)])

        entry = self._json(test_dir)["servers"][0]
        assert "headers" not in entry and "headers_kr" not in entry
        assert "headers" not in store.load()[0]

    def test_removal_cleans_stale_keyring_entries(self, fake_kr, test_dir):
        """历史 headers_kr 条目在下次 save 时清理,不留孤儿凭证。"""
        store = self._store(test_dir)
        (Path(test_dir) / "mcp_servers.json").write_text(json.dumps({"servers": [
            {"id": "srv2", "url": "http://x/sse", "headers_kr": True}]}), encoding="utf-8")
        fake_kr.store[(secrets.SERVICE, "mcp:srv2")] = json.dumps(
            {"Authorization": "Bearer old"})
        store.save([dict(self.SERVER)])
        assert (secrets.SERVICE, "mcp:srv2") not in fake_kr.store, \
            "历史 keyring 条目成为孤儿凭证,必须清掉"

    def test_guardian_style_servers_without_headers_untouched(self, fake_kr, test_dir):
        """守门人模式落盘的元数据(无 headers)不应产生任何 keyring 条目。"""
        store = self._store(test_dir)
        store.save([{"id": "srv1", "name": "demo", "url": "http://x/sse"}])
        assert self._json(test_dir)["servers"][0].get("headers_kr") is None
        assert not any(k[0] == secrets.SERVICE for k in fake_kr.store)

    def test_legacy_plaintext_entry_still_readable(self, no_kr, test_dir):
        """旧格式(明文 headers、无标记)照常读取,下次 save 才迁移。"""
        store = self._store(test_dir)
        legacy = {"servers": [dict(self.SERVER)]}
        (Path(test_dir) / "mcp_servers.json").write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        assert store.load()[0]["headers"] == {"Authorization": "Bearer tok"}


def test_save_key_empty_input_clears_both(no_kr):
    from foxclaw.api.routes.llm_admin import _save_key

    assert _save_key("m1", "") == {"api_key_kr": False, "api_key_obf": ""}


@pytest.mark.parametrize("record,expected", [
    ({"api_key_kr": True, "api_key_obf": ""}, True),
    ({"api_key_kr": False, "api_key_obf": "c2stYWJj"}, True),
    ({"api_key": "sk-legacy"}, True),
    ({"api_key_kr": False, "api_key_obf": ""}, False),
    ({}, False),
])
def test_has_key(record, expected):
    from foxclaw.api.routes.llm_admin import _has_key

    assert _has_key(record) is expected


def test_legacy_base64_is_reversible(no_kr):
    """base64 只是混淆,不要在任何地方当加密用 —— 这条测试的作用是钉住这一点。"""
    raw = _legacy_obf("sk-secret")

    assert secrets.deobf(raw) == "sk-secret"
    assert base64.b64decode(raw).decode() == "sk-secret"


# ── 保管链自检(启动日志 + /health/ready 的数据源) ─────────────────────────


def test_status_keyring_backend(fake_kr):
    st = secrets.status()
    assert st["backend"] == "keyring" and st["ok"] is True and st["hint"] == ""


def test_status_file_vault_backend(file_vault):
    st = secrets.status()
    assert st["backend"] == "file_vault" and st["ok"] is True and st["hint"] == ""


def test_status_none_gives_actionable_hint(no_kr):
    st = secrets.status()
    assert st["backend"] == "none" and st["ok"] is False
    # 提示必须可执行:说清要注入什么变量,而不是让用户去读文档数配置项
    assert "FOXCLAW_CRED_VAULT_KEY" in st["hint"]


def test_backend_probe_is_cached(monkeypatch):
    import sys
    import types

    calls = []

    class _Fail:
        pass

    fake = types.ModuleType("keyring")
    fake.get_keyring = lambda: calls.append(1) or _Fail()
    backends = types.ModuleType("keyring.backends")
    fail_mod = types.ModuleType("keyring.backends.fail")
    fail_mod.Keyring = _Fail
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setitem(sys.modules, "keyring.backends", backends)
    monkeypatch.setitem(sys.modules, "keyring.backends.fail", fail_mod)

    secrets.reset_probe()
    try:
        assert secrets.available() is False
        secrets.available()
        # available() 探测两条保管链:core.secrets 的 keyring 与加密文件
        # Vault 的 keyring(各 1 次,各自缓存)——重复调用不再增长。
        assert len(calls) == 2
    finally:
        secrets.reset_probe()
