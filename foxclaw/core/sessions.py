"""
会话存储(SessionStore)—— 让对话有历史。

对话状态持久化到文件，刷新后保留；同时提供
"所有会话"可回看。本模块把每个会话落盘成一个 JSON 文件(`<data_dir>/sessions/<id>.json`),
提供 建/列/读/追加/改名/删 六个操作。

设计取舍:
  · 用 JSON 文件而非 SQLite —— 会话是低频写、小体量、便于人肉查看/备份/迁移;
  · **线程安全**:对话跑在 `chat-stream` 后台线程,与 FastAPI 请求线程并发 → 全局 RLock
    (与项目"任何跨线程共享状态必须加锁"的铁律一致);
  · 标题自动从首条用户消息提炼,用户也可改名;
  · 列表按 updated_at 倒序,只回轻字段(不回 messages,避免列表接口负载爆炸)。
"""
from __future__ import annotations
import json
import re
import builtins
import threading
import time
import uuid
from pathlib import Path


def _now() -> float:
    return time.time()


def derive_title(text: str, limit: int = 24) -> str:
    """从首条用户消息提炼会话标题:截到首个句读、限长。"""
    s = " ".join(str(text or "").split()).strip()
    if not s:
        return "新会话"
    s = re.split(r"[。！？!?\n\r]", s, 1)[0].strip()
    return (s[:limit] or "新会话")


_MAX_TEXT = 400
_MAX_EVIDENCE = 20
_MAX_TRACE = 40


def _clip(value, limit: int = _MAX_TEXT) -> str:
    return str(value or "")[:limit]


def _evidence_records(items) -> list:
    out = []
    for e in (items or [])[:_MAX_EVIDENCE]:
        if not isinstance(e, dict):
            continue
        rec = {"tool": _clip(e.get("tool")), "kind": _clip(e.get("kind")),
               "status": _clip(e.get("status")), "reason": _clip(e.get("reason")),
               "evidence": []}
        for x in (e.get("evidence") or [])[:8]:
            if isinstance(x, dict):
                rec["evidence"].append({k: _clip(x.get(k))
                                        for k in ("kind", "ref", "label", "source")})
        out.append(rec)
    return out


def _trace_records(items) -> list:
    out = []
    for s in (items or [])[:_MAX_TRACE]:
        if not isinstance(s, dict):
            continue
        rec = {"stage": _clip(s.get("stage"), 40), "round": _clip(s.get("round"), 40),
               "tool": _clip(s.get("tool")), "error": _clip(s.get("error"))}
        steps = s.get("steps") or []
        if isinstance(steps, list):
            rec["steps"] = [
                {k: _clip(st.get(k)) for k in ("tool", "stage", "verified", "result_status")}
                for st in steps[:20] if isinstance(st, dict)
            ]
        out.append(rec)
    return out


def _verification_record(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    keys = ("passed", "status", "tool_calls", "verified", "unverified", "failed",
            "nodes", "warns", "max_delta", "last_delta")
    return {k: value[k] for k in keys if k in value}


def _gate_record(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    try:
        checked = int(value.get("checked") or 0)
    except (TypeError, ValueError):
        checked = 0
    failures = []
    for f in (value.get("failures") or [])[:10]:
        if isinstance(f, dict):
            failures.append({k: _clip(f.get(k)) for k in ("check", "ref", "reason")})
    return {"status": _clip(value.get("status"), 40),
            "checked": checked, "failures": failures}


class SessionStore:
    """文件式会话存储。所有公开方法线程安全。"""

    def __init__(self, base_dir):
        self.base = Path(base_dir)
        self.base.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _path(self, sid: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(sid or "")):
            raise ValueError("非法会话 id")
        return self.base / f"{sid}.json"

    def _read(self, sid: str) -> dict | None:
        try:
            p = self._path(sid)
            if not p.exists():
                return None
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def _write(self, data: dict):
        p = self._path(data["id"])
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        tmp.replace(p)

    def create(self, title: str = "", agent_id: str = "supervisor") -> dict:
        sid = uuid.uuid4().hex[:12]
        data = {"id": sid, "title": (title or "新会话")[:60], "agent_id": agent_id,
                "created_at": _now(), "updated_at": _now(), "messages": []}
        with self._lock:
            self._write(data)
        return self.brief(data)

    def list(self, limit: int = 50) -> list:
        out = []
        with self._lock:
            for p in self.base.glob("*.json"):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        out.append(self.brief(json.load(f)))
                except Exception:
                    continue
        out.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
        return out[:max(1, int(limit))]

    @staticmethod
    def brief(d: dict) -> dict:
        """列表用的轻字段(不含 messages)。"""
        msgs = d.get("messages") or []
        last = ""
        for m in reversed(msgs):
            if m.get("content"):
                last = str(m["content"])[:60]
                break
        return {"id": d.get("id"), "title": d.get("title") or "新会话",
                "agent_id": d.get("agent_id") or "supervisor",
                "created_at": d.get("created_at"), "updated_at": d.get("updated_at"),
                "message_count": len(msgs), "last": last}

    def get(self, sid: str) -> dict | None:
        with self._lock:
            return self._read(sid)

    def append(self, sid: str, role: str, content: str,
               attachments: builtins.list | None = None, *,
               evidence: builtins.list | None = None,
               verification: dict | None = None,
               task_status: str = "",
               finish_gate: dict | None = None,
               tool_trace: builtins.list | None = None) -> bool:
        """追加一条消息;会话不存在则忽略。首条用户消息会顺带定标题。

        attachments 只落盘轻字段(不存 text);evidence/verification/task_status/
        finish_gate/tool_trace 是 assistant 轮的可交付结果,随消息一起落盘,刷新后
        才能把执行过程与证据还原到对应任务。所有列表有上限,避免会话文件膨胀。"""
        if role not in ("user", "assistant") or not content:
            return False
        with self._lock:
            d = self._read(sid)
            if d is None:
                return False
            msgs = d.setdefault("messages", [])
            msg = {"role": role, "content": str(content), "ts": _now()}
            if attachments:
                atts = [
                    {"name": str(a.get("name", ""))[:200],
                     "size": int(a.get("size") or 0),
                     "mime": str(a.get("mime", ""))[:100],
                     "url": str(a.get("url", ""))[:500]}
                    for a in attachments if isinstance(a, dict)
                ]
                if atts:
                    msg["attachments"] = atts
            if role == "assistant":
                ev = _evidence_records(evidence)
                if ev:
                    msg["evidence"] = ev
                ver = _verification_record(verification)
                if ver:
                    msg["verification"] = ver
                if task_status:
                    msg["task_status"] = _clip(task_status, 40)
                gate = _gate_record(finish_gate)
                if gate:
                    msg["finish_gate"] = gate
                trace = _trace_records(tool_trace)
                if trace:
                    msg["tool_trace"] = trace
            msgs.append(msg)
            if role == "user" and (not d.get("title") or d["title"] == "新会话"):
                d["title"] = derive_title(content)
            d["updated_at"] = _now()
            self._write(d)
            return True

    def rename(self, sid: str, title: str) -> bool:
        with self._lock:
            d = self._read(sid)
            if d is None:
                return False
            d["title"] = (title or "新会话")[:60]
            d["updated_at"] = _now()
            self._write(d)
            return True

    def delete(self, sid: str) -> bool:
        with self._lock:
            try:
                p = self._path(sid)
                if p.exists():
                    p.unlink()
                    return True
            except Exception:
                pass
            return False
