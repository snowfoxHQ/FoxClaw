"""C3: 文件读取后若被外部修改,写入/删除必须拒绝,不静默覆盖。"""
from __future__ import annotations

import pytest

from foxclaw.desktop.file_ops import (
    file_delete_sync,
    file_read_sync,
    file_write_sync,
)


def test_read_returns_fingerprint(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("hello", encoding="utf-8")
    r = file_read_sync(str(p))
    assert r["ok"] and r["content"] == "hello"
    fp = r["fingerprint"]
    assert set(fp) == {"size", "mtime_ns", "sha256"}
    assert fp["size"] == 5


def test_write_with_current_fingerprint_succeeds(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("hello", encoding="utf-8")
    fp = file_read_sync(str(p))["fingerprint"]
    r = file_write_sync(str(p), "world", expected_fingerprint=fp)
    assert r["ok"]
    assert p.read_text(encoding="utf-8") == "world"
    assert file_read_sync(str(p))["fingerprint"] != fp


def test_write_after_external_change_refused(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("original", encoding="utf-8")
    fp = file_read_sync(str(p))["fingerprint"]

    p.write_text("external edit", encoding="utf-8")  # 读后外部改动

    r = file_write_sync(str(p), "overwrite", expected_fingerprint=fp)
    assert not r["ok"] and r["external_change"]
    assert p.read_text(encoding="utf-8") == "external edit", "外部改动不能被覆盖"


def test_delete_after_external_change_refused(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("original", encoding="utf-8")
    fp = file_read_sync(str(p))["fingerprint"]
    p.write_text("external edit", encoding="utf-8")

    r = file_delete_sync(str(p), expected_fingerprint=fp)
    assert not r["ok"] and r["external_change"]
    assert p.exists(), "外部改动后不能删除"


def test_write_without_fingerprint_still_works(tmp_path):
    """不携带指纹时保持原有行为(向后兼容)。"""
    p = tmp_path / "a.txt"
    p.write_text("old", encoding="utf-8")
    assert file_write_sync(str(p), "new")["ok"]
    assert p.read_text(encoding="utf-8") == "new"


def test_write_to_deleted_file_with_fingerprint_refused(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("x", encoding="utf-8")
    fp = file_read_sync(str(p))["fingerprint"]
    p.unlink()
    r = file_write_sync(str(p), "recreate", expected_fingerprint=fp)
    assert not r["ok"] and r["external_change"]
    assert not p.exists(), "不能自动重建被删除的文件"


def test_service_layer_rejects_bad_fingerprint_shape(tmp_path):
    import asyncio

    from foxclaw.desktop.service import DesktopService

    svc = DesktopService()
    r = asyncio.run(svc.act("file:write", {
        "path": str(tmp_path / "a.txt"),
        "content": "x",
        "expected_fingerprint": "not-a-dict",
    }))
    assert not r["ok"] and "expected_fingerprint" in r["error"]
