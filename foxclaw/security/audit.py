"""凭证使用审计(凭证隔离基准 §10)。

追加写 JSONL,事件间以 sha256 哈希链相连
(hash = sha256(prev_hash + 规范化事件)),普通 Agent/Worker 改写历史会被
verify() 发现。**事件只含元数据**:调用方严禁把 secret / Authorization Header /
Cookie 放进 reason 等字段(基准 §10 禁止清单);凭证引用(credential_ref)本身
不是机密,允许记录。

audit.append 失败不抛异常(审计降级不阻塞业务),但会写 stderr —— 治理侧应
监控 stderr;Broker 决策路径另有 fail-closed 兜底。
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_FIELDS = (
    "event_id", "timestamp", "task_id", "principal_id", "credential_ref",
    "grant_id", "operation", "resource", "execution_backend", "decision",
    "reason",
)


@dataclass
class CredentialAuditEvent:
    event_id: str
    timestamp: int
    task_id: str
    principal_id: str
    credential_ref: str
    grant_id: str
    operation: str
    resource: str
    execution_backend: str
    decision: str
    reason: str


def _canonical(event: CredentialAuditEvent, prev_hash: str) -> str:
    payload = {f: getattr(event, f) for f in _FIELDS}
    payload["prev_hash"] = prev_hash
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class CredentialAuditLog:
    """追加写审计流。路径由 Broker 进程持有(默认 <data_dir>/credential_audit.jsonl)。"""

    def __init__(self, path: str | Path, clock=time.time) -> None:
        self._path = Path(path)
        self._clock = clock

    def append(self, event: CredentialAuditEvent) -> str:
        """追加一条事件并返回其哈希。失败写 stderr,返回空串(不阻塞业务)。"""
        try:
            prev = self.last_hash()
            if not event.timestamp:
                event.timestamp = int(self._clock())
            digest = hashlib.sha256(_canonical(event, prev).encode("utf-8")).hexdigest()
            record = {"record": {f: getattr(event, f) for f in _FIELDS}, "hash": digest}
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            return digest
        except Exception as e:
            print(f"[CredAudit] ⚠ 审计写入失败: {e}", file=sys.stderr, flush=True)
            return ""

    def last_hash(self) -> str:
        """链尾哈希;空链返回空串(创世纪前驱)。文件不可读 → 抛异常,由 append 兜底。"""
        if not self._path.exists():
            return ""
        lines = [ln for ln in self._path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return ""
        return str(json.loads(lines[-1]).get("hash") or "")

    def verify(self) -> tuple[bool, str]:
        """重放哈希链,返回 (ok, 首个断链原因)。空链 → (True, "")。"""
        if not self._path.exists():
            return True, ""
        prev = ""
        for ln in self._path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                event = CredentialAuditEvent(**{f: rec["record"][f] for f in _FIELDS})
                digest = str(rec.get("hash") or "")
            except Exception as e:
                return False, f"记录不可解析: {e}"
            expect = hashlib.sha256(_canonical(event, prev).encode("utf-8")).hexdigest()
            if digest != expect:
                return False, f"哈希不匹配 event_id={event.event_id}"
            prev = digest
        return True, ""
