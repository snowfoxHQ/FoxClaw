"""SQLite 连接初始化与并发协调：统一建连、WAL 校验、按路径串行化。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def _lock_for(path: str | os.PathLike[str]) -> threading.RLock:
    key = _key(path)
    with _GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def connect(path: str | os.PathLike[str], *, timeout: float = 5.0) -> sqlite3.Connection:
    """统一连接入口：默认 5s busy timeout，避免各调用点各自遗漏。"""
    return sqlite3.connect(os.fspath(path), timeout=timeout)


@contextmanager
def connection(
    path: str | os.PathLike[str], *, timeout: float = 5.0
) -> Iterator[sqlite3.Connection]:
    """短连接作用域：按规范化绝对路径串行化，退出时 commit/rollback 并 close。"""
    with _lock_for(path):
        conn = connect(path, timeout=timeout)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def ensure_wal(conn: sqlite3.Connection) -> None:
    """设置 WAL 并校验返回值；SQLite 可能静默忽略，失败即抛。"""
    row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    mode = str(row[0]).lower() if row else ""
    if mode != "wal":
        raise sqlite3.OperationalError(f"PRAGMA journal_mode=WAL failed: {mode!r}")


@contextmanager
def initialized_connection(
    path: str | os.PathLike[str], *, timeout: float = 5.0
) -> Iterator[sqlite3.Connection]:
    """初始化阶段用：在串行化作用域内设置 WAL 并校验返回值。"""
    with connection(path, timeout=timeout) as conn:
        ensure_wal(conn)
        yield conn
