"""C2: MCP headers 不进主进程——不解密、不落盘，无守门人即拒绝。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import foxclaw.api as _api
import foxclaw.skills.mcp_store as _ms
import foxclaw.skills.review as _review
from foxclaw.api.routes import ahs as _ahs
from foxclaw.skills.mcp_store import McpStore


def test_load_never_decrypts_headers(monkeypatch, tmp_path):
    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": [
        {"id": "s1", "url": "https://x", "headers_kr": True}]}), encoding="utf-8")

    def _boom(*_args, **_kwargs):
        raise AssertionError("C2: load 不得从 keyring 解密 headers")

    monkeypatch.setattr(_ms._secrets, "load", _boom)
    out = McpStore(tmp_path).load()
    assert out == [{"id": "s1", "url": "https://x"}]


def test_save_drops_headers_and_never_stores_them(monkeypatch, tmp_path, capsys):
    def _boom(*_args, **_kwargs):
        raise AssertionError("C2: save 不得把 headers 存 keyring")

    monkeypatch.setattr(_ms._secrets, "store", _boom)
    McpStore(tmp_path).save([{"id": "s1", "url": "https://x",
                              "headers": {"Authorization": "Bearer SECRET"}}])
    data = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert data["servers"] == [{"id": "s1", "url": "https://x"}]
    assert "SECRET" not in json.dumps(data)
    assert "守门人" in capsys.readouterr().err


def test_save_cleans_legacy_keyring_entries(monkeypatch, tmp_path):
    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": [
        {"id": "old", "headers_kr": True, "url": "https://x"}]}), encoding="utf-8")
    deleted = []
    monkeypatch.setattr(_ms._secrets, "delete", lambda name: deleted.append(name))
    McpStore(tmp_path).save([{"id": "new", "url": "https://y"}])
    assert "mcp:old" in deleted


def test_legacy_plaintext_headers_still_read_until_c7(tmp_path):
    """历史明文 headers 仍按兼容路径读取。"""
    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": [
        {"id": "s1", "url": "https://x",
         "headers": {"Authorization": "Bearer LEGACY"}}]}), encoding="utf-8")
    out = McpStore(tmp_path).load()
    assert out[0]["headers"]["Authorization"] == "Bearer LEGACY"


def _payload(**kwargs):
    base = dict(id="s1", name="s1", url="https://x",
                headers={}, transport="streamable_http")
    base.update(kwargs)
    return _ahs.McpServerPayload(**base)


def test_api_rejects_headers_without_guardian(monkeypatch):
    monkeypatch.setattr(_review, "review_mcp_server",
                        lambda url: {"verdict": "allow", "warnings": []})
    monkeypatch.setattr(_api, "current_os", lambda: SimpleNamespace(sentinel=None))
    with pytest.raises(Exception) as exc:
        asyncio.run(_ahs.mcp_add_server(
            _payload(headers={"Authorization": "Bearer X"})))
    assert "guardian_required" in str(exc.value)


def test_api_hands_headers_to_guardian_once(monkeypatch):
    monkeypatch.setattr(_review, "review_mcp_server",
                        lambda url: {"verdict": "allow", "warnings": []})
    captured = {}

    def _guardian(cfg):
        captured.update(cfg)
        return []

    fake_os = SimpleNamespace(
        sentinel=object(), mcp_add_server_guardian=_guardian,
        skill_registry=SimpleNamespace(register=lambda s: None),
        skill_store=SimpleNamespace(save=lambda reg: None),
        mcp_store=SimpleNamespace(save=lambda servers: None),
        sync_mcp_servers_to_sentinel=lambda: None)
    monkeypatch.setattr(_api, "current_os", lambda: fake_os)
    monkeypatch.setattr(_api, "os_instance", lambda: fake_os)
    out = asyncio.run(_ahs.mcp_add_server(
        _payload(headers={"Authorization": "Bearer X"})))
    assert out["ok"] is True
    assert captured["headers"]["Authorization"] == "Bearer X"
