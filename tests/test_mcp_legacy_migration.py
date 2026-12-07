"""C7-B1: MCP 历史 headers 双写安全存储(仅准备,不剥离、不改变执行链路)。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import foxclaw.skills.mcp_store as _ms
from foxclaw.skills.mcp_client import _norm

LEGACY = {"Authorization": "Bearer LEGACY"}


def _write(path, servers):
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return path


def test_norm_preserves_headers_ref_without_changing_execution_fields():
    cfg = {"id": "s1", "url": "https://x", "headers": dict(LEGACY),
           "headers_ref": "mcp:s1:headers"}
    out = _norm(cfg)
    assert out["headers_ref"] == "mcp:s1:headers"
    assert out["headers"] == LEGACY, "执行侧仍只读 headers,不得因引用标记改变"
    assert out["url"] == "https://x" and out["transport"] == "streamable_http"
    assert _norm({"id": "s2", "url": "https://y"})["headers_ref"] == ""


def test_migrate_double_writes_and_marks_ref(monkeypatch, tmp_path):
    stored = {}
    monkeypatch.setattr(_ms._secrets, "store",
                        lambda name, value: stored.__setitem__(name, value) or True)
    p = _write(tmp_path / "mcp_servers.json",
               [{"id": "s1", "url": "https://x", "headers": dict(LEGACY)}])
    servers = _ms.McpStore(tmp_path).load()

    out = _ms.McpStore(tmp_path).migrate_legacy_headers(servers)

    assert out == {"stored": 1, "failed": 0}
    assert stored["mcp:s1:headers"] == json.dumps(LEGACY, ensure_ascii=False)
    doc = json.loads(p.read_text())["servers"][0]
    assert doc["headers"] == LEGACY, "配置里的 headers 仍保留,是运行时实际凭证源"
    assert doc["headers_ref"] == "mcp:s1:headers"


def test_migrate_failure_keeps_config_and_connection(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(_ms._secrets, "store", lambda name, value: False)
    p = _write(tmp_path / "mcp_servers.json",
               [{"id": "s1", "url": "https://x", "headers": dict(LEGACY)}])
    before = p.read_text()
    servers = _ms.McpStore(tmp_path).load()

    out = _ms.McpStore(tmp_path).migrate_legacy_headers(servers)

    assert out == {"stored": 0, "failed": 1}
    assert p.read_text() == before, "双写失败必须保留原配置"
    assert "headers_ref" not in servers[0]
    err = capsys.readouterr().err
    assert "1 条历史 headers 双写安全存储失败" in err
    assert "LEGACY" not in err, "告警不得回显凭证值"


def test_migrate_skips_already_marked_entry(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(_ms._secrets, "store",
                        lambda name, value: calls.append(name) or True)
    p = _write(tmp_path / "mcp_servers.json",
               [{"id": "s1", "url": "https://x", "headers": dict(LEGACY),
                 "headers_ref": "mcp:s1:headers"}])
    servers = _ms.McpStore(tmp_path).load()

    out = _ms.McpStore(tmp_path).migrate_legacy_headers(servers)

    assert out == {"stored": 0, "failed": 0} and calls == []
    assert p.read_text() == json.dumps({"servers": [{
        "id": "s1", "url": "https://x", "headers": LEGACY,
        "headers_ref": "mcp:s1:headers"}]})


def test_cleanup_does_not_delete_secure_ref(monkeypatch, tmp_path):
    deleted = []
    monkeypatch.setattr(_ms._secrets, "delete", lambda name: deleted.append(name))
    _write(tmp_path / "mcp_servers.json", [{
        "id": "s1", "url": "https://x", "headers_kr": True,
        "headers_ref": "mcp:s1:headers"}])
    _ms.McpStore(tmp_path).save([])
    assert "mcp:s1" not in deleted, "新增安全引用不得被历史清理逻辑误删"


def test_sync_checks_sentinel_register_result(monkeypatch, capsys):
    import foxclaw as _foxclaw

    os_inst = _foxclaw.Foxclaw.__new__(_foxclaw.Foxclaw)
    os_inst.sentinel = SimpleNamespace(mcp_register=lambda servers: False)
    os_inst.mcp_manager = SimpleNamespace(servers=lambda: [])
    assert os_inst.sync_mcp_servers_to_sentinel() is False
    assert "同步守门人失败" in capsys.readouterr().err

    os_inst.sentinel = SimpleNamespace(mcp_register=lambda servers: True)
    assert os_inst.sync_mcp_servers_to_sentinel() is True

    os_inst.sentinel = None
    assert os_inst.sync_mcp_servers_to_sentinel() is True
