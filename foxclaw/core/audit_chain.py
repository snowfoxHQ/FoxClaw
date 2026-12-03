"""Hash-chained audit JSONL: detects post-hoc modification of audit records.

Each line carries two fields:

    prev_hash = hash of the previous line (GENESIS for the first line)
    hash      = sha256(canonical(line without hash))

``verify()`` recomputes each line; a modified line fails its hash check and a
removed line breaks the successor's prev_hash.

Notes:
  · Old files whose lines have no hash field are skipped as legacy records.
  · The chain assumes a single writer process; multiple processes appending to
    the same directory would conflict on prev_hash.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

GENESIS = "0" * 64

_TAIL_WINDOW = 65536


def _canonical(rec: dict) -> bytes:
    """稳定序列化:sort_keys + 紧凑分隔符,保证跨进程/跨版本重算一致。"""
    return json.dumps(rec, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str).encode("utf-8")


def link(rec: dict, prev_hash: str = GENESIS) -> dict:
    """给一行记录接上链,返回**新** dict(不改入参,便于调用方继续用原始 rec)。"""
    body = dict(rec)
    body["prev_hash"] = prev_hash
    body["hash"] = hashlib.sha256(_canonical(body)).hexdigest()
    return body


def tail_hash(path) -> str:
    """读文件最后一条带 hash 的记录的 hash;不存在/空/无链 → GENESIS。

    倒着找而不是顺着读:审计文件可能很长,重启续链只需要最后一行;
    尾部若有写一半的残行(进程被杀),跳过继续往前找。
    """
    p = Path(path)
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - _TAIL_WINDOW))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return GENESIS
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        h = rec.get("hash")
        if isinstance(h, str) and h:
            return h
    return GENESIS


def verify(path) -> tuple:
    """校验整条链 → (ok, 已校验条数, 问题描述)。

    问题描述为空串表示通过;不通过时给出「第几行 + 断在哪」,便于人工定位。
    """
    p = Path(path)
    if not p.exists():
        return True, 0, ""
    prev = GENESIS
    n = 0
    try:
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    return False, n, f"第 {i} 行不是合法 JSON"
                h = rec.get("hash")
                if not h:
                    continue
                if rec.get("prev_hash") != prev:
                    return False, n, (f"第 {i} 行链断:prev_hash 与上一条 hash 不符"
                                      "(中间记录被删或被挪动)")
                body = {k: v for k, v in rec.items() if k != "hash"}
                if hashlib.sha256(_canonical(body)).hexdigest() != h:
                    return False, n, f"第 {i} 行内容被改(hash 不匹配)"
                prev = h
                n += 1
    except OSError as e:
        return False, n, f"读取失败: {e}"
    return True, n, ""


def _main(argv: list) -> int:
    if not argv:
        print("用法: python -m foxclaw.core.audit_chain <audit.jsonl> [...]")
        return 2
    bad = 0
    for p in argv:
        ok, n, msg = verify(p)
        print(f"{p}: {'OK' if ok else 'BROKEN'} ({n} 条)" + (f" - {msg}" if msg else ""))
        if not ok:
            bad = 1
    return bad


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
