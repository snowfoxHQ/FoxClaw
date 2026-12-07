"""C7-A: 历史明文/Base64 凭证读取即迁移,且凭证不因收紧而失效。"""
from __future__ import annotations

import base64
import json

import pytest

from foxclaw.core import secrets

KEY = "sk-legacy-123"


def _obf(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


class _FakeKeyring:
    def __init__(self):
        self.store = {}

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def get_password(self, service, user):
        return self.store.get((service, user))

    def delete_password(self, service, user):
        self.store.pop((service, user), None)


@pytest.fixture
def kr(monkeypatch):
    fake = _FakeKeyring()
    monkeypatch.setattr(secrets, "_keyring", lambda: fake)
    from foxclaw.security import secret_file
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    monkeypatch.delenv("FOXCLAW_CRED_VAULT_KEY", raising=False)
    return fake


@pytest.fixture
def no_storage(monkeypatch):
    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    from foxclaw.security import secret_file
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    monkeypatch.delenv("FOXCLAW_CRED_VAULT_KEY", raising=False)


def _models(path, entry):
    path.write_text(json.dumps([entry], ensure_ascii=False), encoding="utf-8")
    return path


def test_load_with_source_distinguishes_sources(kr):
    assert secrets.load_with_source("a", _obf(KEY)) == (KEY, secrets.SRC_BASE64)
    assert secrets.load_with_source("b", KEY) == (KEY, secrets.SRC_PLAINTEXT)
    assert secrets.store("c", KEY) is True
    assert secrets.load_with_source("c", "") == (KEY, secrets.SRC_KEYRING)
    assert secrets.load("a", _obf(KEY)) == KEY, "load() 兼容入口不得变化"


def test_migrate_base64_strips_config(kr, tmp_path):
    p = _models(tmp_path / "custom_models.json",
                {"name": "m", "api_key_obf": _obf(KEY), "base_url": "https://x"})
    assert secrets.migrate_custom_key("m", KEY, secrets.SRC_BASE64, p) is True
    entry = json.loads(p.read_text())[0]
    assert "api_key_obf" not in entry and "api_key" not in entry
    assert entry["api_key_kr"] is True
    assert kr.store[(secrets.SERVICE, "m")] == KEY
    assert secrets.load("m", "") == KEY


def test_migrate_plaintext_strips_config(kr, tmp_path):
    p = _models(tmp_path / "custom_models.json", {"name": "m", "api_key": KEY})
    assert secrets.migrate_custom_key("m", KEY, secrets.SRC_PLAINTEXT, p) is True
    entry = json.loads(p.read_text())[0]
    assert "api_key" not in entry
    assert entry["api_key_kr"] is True


def test_migrate_is_noop_for_secure_source(kr, tmp_path):
    p = _models(tmp_path / "custom_models.json", {"name": "m", "api_key_kr": True})
    before = p.read_text()
    assert secrets.migrate_custom_key("m", KEY, secrets.SRC_KEYRING, p) is False
    assert p.read_text() == before


def test_migration_failure_keeps_credential_usable(no_storage, tmp_path, capsys):
    p = _models(tmp_path / "custom_models.json", {"name": "m", "api_key": KEY})
    before = p.read_text()
    assert secrets.migrate_custom_key("m", KEY, secrets.SRC_PLAINTEXT, p) is False
    assert p.read_text() == before, "迁移失败必须保留原配置"
    assert secrets.load("m", KEY) == KEY, "凭证仍可用"
    assert "原配置保留" in capsys.readouterr().err


def test_model_router_read_triggers_migration(kr, tmp_path, monkeypatch):
    from foxclaw.core.model_router import ModelRouter

    monkeypatch.setenv("FOXCLAW_DATA_DIR", str(tmp_path))
    p = _models(tmp_path / "custom_models.json", {
        "name": "m", "api_key_obf": _obf(KEY),
        "base_url": "https://api.example.com/v1", "model": "gpt-x"})
    router = ModelRouter.__new__(ModelRouter)
    client, model, err = router._build_custom_client("m")
    assert err == "" and model == "gpt-x" and client is not None
    assert "api_key_obf" not in json.loads(p.read_text())[0]
    assert kr.store[(secrets.SERVICE, "m")] == KEY


def test_hkc_read_triggers_migration(kr, tmp_path):
    import foxclaw.knowledge as _knowledge

    p = _models(tmp_path / "custom_models.json", {
        "name": "m", "api_key_obf": _obf(KEY),
        "base_url": "https://x", "model": "g"})
    got = _knowledge._read_custom_model(tmp_path, "m")
    assert got[0] == KEY
    assert "api_key_obf" not in json.loads(p.read_text())[0]


def test_skill_store_migrates_legacy_credentials(kr, tmp_path):
    from foxclaw.skills import SkillRegistry
    from foxclaw.skills.store import SkillStore

    (tmp_path / "user_skills.json").write_text(json.dumps({
        "skills": [{"id": "web:demo", "name": "demo", "description": "d",
                    "kind": "web_api", "endpoint": "https://example.test",
                    "http_headers": {"Authorization": "Bearer legacy"}}],
        "overrides": {}}), encoding="utf-8")
    SkillStore(tmp_path).load(SkillRegistry())
    text = (tmp_path / "user_skills.json").read_text()
    assert "Bearer legacy" not in text, "历史明文必须从配置剥离"
    assert kr.store[(secrets.SERVICE, "skill:web:demo:http_headers")] == \
        json.dumps({"Authorization": "Bearer legacy"}, ensure_ascii=False)


def test_mcp_store_counts_legacy_headers_without_echo(tmp_path, capsys):
    from foxclaw.skills.mcp_store import McpStore

    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": [
        {"id": "s1", "headers": {"Authorization": "Bearer legacy"}}]}), encoding="utf-8")
    out = McpStore(tmp_path).load()
    assert out[0]["headers"] == {"Authorization": "Bearer legacy"}, "兼容读取不得变化"
    err = capsys.readouterr().err
    assert "1 条历史明文 MCP headers" in err
    assert "Bearer legacy" not in err, "计数告警不得回显凭证值"
