"""文件读写后端：标准库 pathlib（跨平台）。

写入/删除可携带读取时拿到的 fingerprint,若期间文件被外部改动则拒绝操作,
不静默覆盖、不自动还原。fingerprint 由 size + mtime_ns + 内容摘要组成。
"""
import hashlib
from pathlib import Path


def _fingerprint(p: Path) -> dict:
    st = p.stat()
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}


def file_read_sync(path: str, limit: int = 1_000_000) -> dict:
    p = Path(path)
    if not p.exists():
        return {"ok": False, "error": f"文件不存在: {path}"}
    if not p.is_file():
        return {"ok": False, "error": f"不是文件: {path}"}
    try:
        data = p.read_bytes()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if len(data) > limit:
        return {"ok": False, "error": f"文件过大({len(data)}B > {limit}B)，拒绝读取"}
    text = data.decode("utf-8", errors="replace")
    st = p.stat()
    return {
        "ok": True,
        "path": str(p),
        "size": len(data),
        "content": text,
        "fingerprint": _fingerprint(p),
    }


def file_write_sync(path: str, content: str, append: bool = False,
                    expected_fingerprint: dict | None = None) -> dict:
    p = Path(path)
    if expected_fingerprint is not None:
        if not p.exists():
            return {"ok": False, "external_change": True,
                    "error": "文件在读取后被删除,拒绝写入(不自动重建)"}
        try:
            current = _fingerprint(p)
        except Exception as e:
            return {"ok": False, "external_change": True,
                    "error": f"无法校验文件当前状态: {type(e).__name__}: {e}"}
        if current != expected_fingerprint:
            return {"ok": False, "external_change": True,
                    "error": "文件在读取后被外部修改,拒绝覆盖(不自动还原)"}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with p.open(mode, encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "path": str(p),
            "fingerprint": _fingerprint(p), "append": append}


def file_delete_sync(path: str, expected_fingerprint: dict | None = None) -> dict:
    p = Path(path)
    if not p.exists():
        return {"ok": False, "error": f"文件不存在: {path}"}
    if not p.is_file():
        return {"ok": False, "error": f"不是文件(拒绝删除目录): {path}"}
    if expected_fingerprint is not None:
        try:
            current = _fingerprint(p)
        except Exception as e:
            return {"ok": False, "external_change": True,
                    "error": f"无法校验文件当前状态: {type(e).__name__}: {e}"}
        if current != expected_fingerprint:
            return {"ok": False, "external_change": True,
                    "error": "文件在读取后被外部修改,拒绝删除(不自动还原)"}
    try:
        p.unlink()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "path": str(p)}
