"""Hash-chained audit JSONL: detects post-hoc modification of audit records.

Each line carries two fields:

    prev_hash = hash of the previous line (GENESIS for the first line)
    hash      = sha256(canonical(line without hash/mac))

When ``FOXCLAW_AUDIT_CHAIN_KEY`` (or an explicit key) is configured, every
chained line also carries ``mac = HMAC-SHA256(key, hash)`` so an attacker who
can rewrite the file cannot silently recompute a whole valid chain without the
secret.

Legacy policy:
  · Unchained rows (no ``hash``) are tolerated only as a contiguous leading
    prefix of pre-chain history. They are counted separately by ``verify``.
  · Any unchained row after a chained row started, or interleaved in the chain,
    is a verification failure (prevents stripping ``hash`` to hide edits).

``verify()`` recomputes each line; a modified line fails its hash check and a
removed line breaks the successor's prev_hash.

Notes:
  · The chain assumes a single writer process; multiple processes appending to
    the same directory would conflict on prev_hash.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from pathlib import Path

GENESIS = "0" * 64
KEY_ENV = "FOXCLAW_AUDIT_CHAIN_KEY"

_TAIL_WINDOW = 65536
_APPEND_LOCK = threading.Lock()


def chain_key(key=None) -> bytes:
    """审计链签名密钥:显式入参 > 环境变量;未配置返回空 bytes(无密钥模式)。"""
    if key is None:
        raw = os.environ.get(KEY_ENV, "")
    else:
        raw = key
    if isinstance(raw, bytes):
        return raw
    return str(raw or "").strip().encode("utf-8")


def _canonical(rec: dict) -> bytes:
    """稳定序列化:sort_keys + 紧凑分隔符,保证跨进程/跨版本重算一致。"""
    return json.dumps(rec, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str).encode("utf-8")


def link(rec: dict, prev_hash: str = GENESIS, key=None) -> dict:
    """给一行记录接上链,返回**新** dict(不改入参,便于调用方继续用原始 rec)。"""
    body = {k: v for k, v in dict(rec).items() if k not in ("hash", "mac")}
    body["prev_hash"] = prev_hash
    body["hash"] = hashlib.sha256(_canonical(body)).hexdigest()
    key_bytes = chain_key(key)
    if key_bytes:
        body["mac"] = hmac.new(
            key_bytes, body["hash"].encode("ascii"), hashlib.sha256
        ).hexdigest()
    return body


def _repair_tail(path: Path) -> None:
    """若文件尾部有崩溃留下的半行，截断到最后一条完整行边界再追加。"""
    if not path.exists():
        return
    try:
        with open(path, "rb+") as f:
            f.seek(0, 2)
            size = f.tell()
            if size == 0:
                return
            f.seek(size - 1)
            if f.read(1) == b"\n":
                return
            start = max(0, size - _TAIL_WINDOW)
            f.seek(start)
            chunk = f.read()
            idx = chunk.rfind(b"\n")
            cut = (start + idx + 1) if idx >= 0 else 0
            f.truncate(cut)
    except OSError:
        pass


def append_record(path, record: dict) -> None:
    """线程安全追加一行 JSONL：先修复尾部残行，再写入并 fsync。"""
    p = Path(path)
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    with _APPEND_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        _repair_tail(p)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass


def tail_hash(path) -> str:
    """读文件最后一条带 hash 的记录的 hash;不存在/空/无链 → GENESIS。

    倒着找而不是顺着读:审计文件可能很长,重启续链只需要最后一行;
    尾部若有写一半的残行(进程被杀),跳过继续往前找。
    legacy(无 hash)前缀不会被当作链尾。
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
        if not isinstance(rec, dict):
            continue
        h = rec.get("hash")
        if isinstance(h, str) and h:
            return h
    if size > _TAIL_WINDOW:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return GENESIS
        for line in reversed(lines):
            line = line.strip()
            try:
                rec = json.loads(line)
            except Exception:
                continue
            h = rec.get("hash") if isinstance(rec, dict) else None
            if isinstance(h, str) and h:
                return h
    return GENESIS


def verify_detailed(path, key=None) -> dict:
    """校验整条链并返回结构化结果,供接口/回放审计使用。

    返回字段:
      ok        是否通过
      chained   已校验的带 hash 记录数
      legacy    链前缀中无 hash 的 legacy 记录数
      total     非空行总数(chained + legacy)
      tail_hash 最后一条有效链记录的 hash(无则 GENESIS)
      signed    本次校验是否启用 HMAC 密钥
      message   失败原因(通过时为空串)
    """
    p = Path(path)
    key_bytes = chain_key(key)
    result = {
        "ok": True,
        "chained": 0,
        "legacy": 0,
        "total": 0,
        "tail_hash": GENESIS,
        "signed": bool(key_bytes),
        "message": "",
    }
    if not p.exists():
        return result
    prev = GENESIS
    chained = 0
    legacy = 0
    total = 0
    started = False

    def fail(message: str) -> dict:
        out = dict(result)
        out.update({
            "ok": False,
            "chained": chained,
            "legacy": legacy,
            "total": total,
            "tail_hash": prev,
            "message": message,
        })
        return out

    try:
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                total += 1
                try:
                    rec = json.loads(line)
                except Exception:
                    return fail(f"第 {i} 行不是合法 JSON")
                if not isinstance(rec, dict):
                    return fail(f"第 {i} 行不是 JSON 对象")
                h = rec.get("hash")
                if not h:
                    if started:
                        return fail(
                            f"第 {i} 行缺少 hash(legacy 未链记录只允许位于链前缀)"
                        )
                    legacy += 1
                    continue
                if not isinstance(h, str):
                    return fail(f"第 {i} 行 hash 字段不是字符串")
                if rec.get("prev_hash") != prev:
                    return fail(
                        f"第 {i} 行链断:prev_hash 与上一条 hash 不符"
                        "(中间记录被删或被挪动)"
                    )
                body = {k: v for k, v in rec.items() if k not in ("hash", "mac")}
                if hashlib.sha256(_canonical(body)).hexdigest() != h:
                    return fail(f"第 {i} 行内容被改(hash 不匹配)")
                if key_bytes:
                    mac = rec.get("mac")
                    if not isinstance(mac, str) or not mac:
                        return fail(
                            f"第 {i} 行缺少链 MAC(已配置签名密钥,链不完整)"
                        )
                    expected = hmac.new(
                        key_bytes, h.encode("ascii"), hashlib.sha256
                    ).hexdigest()
                    if not hmac.compare_digest(mac, expected):
                        return fail(f"第 {i} 行链 MAC 不匹配(内容被改或密钥不符)")
                prev = h
                chained += 1
                started = True
    except OSError as e:
        return fail(f"读取失败: {e}")
    result.update({
        "chained": chained,
        "legacy": legacy,
        "total": total,
        "tail_hash": prev,
    })
    return result


def verify(path, key=None) -> tuple:
    """校验整条链 → (ok, 已校验条数, 问题描述)。

    问题描述为空串表示通过;不通过时给出「第几行 + 断在哪」,便于人工定位。
    legacy 前缀不计入已校验条数,但会在 verify_detailed 的 legacy 字段单独报告。
    """
    d = verify_detailed(path, key=key)
    return d["ok"], d["chained"], d["message"]


def _main(argv: list) -> int:
    if not argv:
        print("用法: FOXCLAW_AUDIT_CHAIN_KEY=... python -m foxclaw.core.audit_chain "
              "<audit.jsonl> [...]")
        return 2
    bad = 0
    for p in argv:
        d = verify_detailed(p)
        extra = ""
        if d["legacy"]:
            extra += f", legacy {d['legacy']} 条前缀"
        if d["signed"]:
            extra += ", HMAC 已验签"
        ok, n, msg = d["ok"], d["chained"], d["message"]
        print(f"{p}: {'OK' if ok else 'BROKEN'} ({n} 条{extra})"
              + (f" - {msg}" if msg else ""))
        if not ok:
            bad = 1
    return bad


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
