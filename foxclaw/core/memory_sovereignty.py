"""记忆主权层与夜间 dreaming（Episode → Profile → Semantic）。

在既有 HMR 写入准入 / 反投毒 / 敏感闸门之上补用户可见、可编辑、可删除的
Profile 事实层：
  · Episode：带时间戳与出处渠道的事件流，append-only；
  · Profile：从事件蒸馏出的可管理事实，带出处链（episode/channel/session），
    用户可查看、改措辞、删除，改动留审计；
  · Semantic：夜间 dreaming 确定性压缩（复用 evaluate_write 与敏感分类器），
    只让过准入的耐久事实入档，并标出长期未强化的过期候选。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

from .memory_admission import STATED, evaluate_write
from .sensitive_write import SensitivityClassifier

MAX_EPISODES = 500
MAX_FACTS = 500
MAX_AUDIT = 200


def _id(prefix: str, raw: str) -> str:
    return f"{prefix}_{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


class MemorySovereigntyStore:
    """线程安全、JSON 原子落盘的三层个人记忆视图。"""

    def __init__(self, persist_path: str | Path | None = None,
                 clock: Callable[[], datetime] | None = None,
                 on_delete: Callable[[str], None] | None = None,
                 stale_days: int = 90):
        self.persist_path = Path(persist_path) if persist_path else None
        self.clock = clock or datetime.now
        self.on_delete = on_delete
        self.stale_days = max(1, int(stale_days))
        self._lock = threading.RLock()
        self._state = {"episodes": [], "facts": [], "audit": [],
                       "last_dream": None, "semantic": []}
        if self.persist_path and self.persist_path.exists():
            self._load()

    def _load(self):
        try:
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in self._state:
                    if k in data:
                        self._state[k] = data[k]
        except Exception:
            pass

    def _save(self):
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.persist_path)
        except OSError:
            pass

    def _audit(self, action: str, **fields):
        self._state["audit"].append(
            {"ts": self.clock().isoformat(), "action": action, **fields})
        self._state["audit"] = self._state["audit"][-MAX_AUDIT:]

    def append_episode(self, content: str, *, source: str = "user",
                       agent_id: str = "", session: str = "",
                       tags: list | None = None) -> dict:
        text = str(content or "").strip()
        if not text:
            raise ValueError("事件内容不能为空")
        now = self.clock().isoformat()
        ep = {
            "id": _id("ep", f"{now}:{text[:120]}"),
            "ts": now, "source": source or "user", "agent_id": agent_id,
            "session": session, "content": text[:2000],
            "tags": [str(t) for t in (tags or [])], "distilled": False,
        }
        with self._lock:
            self._state["episodes"].append(ep)
            self._state["episodes"] = self._state["episodes"][-MAX_EPISODES:]
            self._audit("episode", episode_id=ep["id"], source=ep["source"])
            self._save()
            return dict(ep)

    def episodes(self, limit: int = 50, *, undistilled: bool = False) -> list[dict]:
        with self._lock:
            rows = self._state["episodes"]
            if undistilled:
                rows = [e for e in rows if not e.get("distilled")]
            return [dict(e) for e in rows[-max(1, int(limit)):]]

    def _distill(self, content: str, *, episode: dict | None = None,
                 source_tag: str | None = None, context: dict | None = None,
                 skip_calibration: bool = False) -> dict:
        ep = episode or {}
        verdict = evaluate_write(
            content, explicit_source_tag=source_tag, context=context,
            existing_contents=[f["content"] for f in self._state["facts"]
                               if f["status"] == "active"],
            skip_calibration=skip_calibration)
        if not verdict.allowed:
            return {"ok": False, "code": "admission_rejected", "reason": verdict.reason}
        hits = SensitivityClassifier().classify(content)
        if hits:
            return {"ok": False, "code": "blocked_sensitive",
                    "categories": sorted({h.category for h in hits})}
        now = self.clock().isoformat()
        fact = {
            "id": _id("fact", f"{now}:{content[:120]}"),
            "content": str(content).strip()[:1000],
            "source_tag": verdict.source_tag or STATED,
            "tags": list(ep.get("tags") or []),
            "provenance": {
                "episode_id": ep.get("id", ""),
                "source": ep.get("source", ""),
                "session": ep.get("session", ""),
                "ts": ep.get("ts", now),
            },
            "created_at": now, "updated_at": now,
            "status": "active", "amendments": [],
        }
        self._state["facts"].append(fact)
        self._state["facts"] = self._state["facts"][-MAX_FACTS:]
        self._audit("distill", fact_id=fact["id"], source_tag=fact["source_tag"])
        return {"ok": True, "fact": dict(fact)}

    def distill_fact(self, content: str, *, episode_id: str = "",
                     source_tag: str | None = None, context: dict | None = None,
                     agent_id: str = "", skip_calibration: bool = False) -> dict:
        with self._lock:
            ep = next((e for e in self._state["episodes"]
                       if e["id"] == episode_id), None) if episode_id else None
            return self._distill(content, episode=ep, source_tag=source_tag,
                                 context=context,
                                 skip_calibration=skip_calibration)

    def list_facts(self, status: str = "active", tag: str | None = None) -> list[dict]:
        with self._lock:
            return [dict(f) for f in self._state["facts"]
                    if f["status"] == status
                    and (not tag or tag in f.get("tags") or tag in f["content"])]

    def get_fact(self, fact_id: str) -> dict | None:
        with self._lock:
            return next((dict(f) for f in self._state["facts"]
                         if f["id"] == fact_id), None)

    def edit_fact(self, fact_id: str, content: str, reason: str = "") -> dict:
        text = str(content or "").strip()
        if not text:
            return {"ok": False, "code": "empty_content"}
        with self._lock:
            fact = next((f for f in self._state["facts"]
                         if f["id"] == fact_id and f["status"] == "active"), None)
            if fact is None:
                return {"ok": False, "code": "unknown_fact"}
            fact["amendments"].append({
                "ts": self.clock().isoformat(), "before": fact["content"],
                "after": text[:1000], "reason": str(reason)[:200],
            })
            fact["content"] = text[:1000]
            fact["source_tag"] = STATED  # 用户亲自改写 = 用户明确陈述
            fact["updated_at"] = self.clock().isoformat()
            self._audit("edit", fact_id=fact_id)
            self._save()
            return {"ok": True, "fact": dict(fact)}

    def delete_fact(self, fact_id: str, reason: str = "") -> dict:
        with self._lock:
            fact = next((f for f in self._state["facts"]
                         if f["id"] == fact_id and f["status"] == "active"), None)
            if fact is None:
                return {"ok": False, "code": "unknown_fact"}
            fact["status"] = "deleted"
            fact["deleted_at"] = self.clock().isoformat()
            fact["delete_reason"] = str(reason)[:200]
            self._audit("delete", fact_id=fact_id, reason=fact["delete_reason"])
            self._save()
        if self.on_delete is not None:
            try:
                self.on_delete(fact_id)
            except Exception:
                pass
        return {"ok": True, "fact_id": fact_id, "status": "deleted"}

    def dream(self) -> dict:
        """夜间压缩：把未蒸馏事件过准入后写入 Profile，并产出语义摘要与过期候选。"""
        now = self.clock()
        distilled, rejected = [], []
        with self._lock:
            from .memory_admission import calibration_check
            pending = [e for e in self._state["episodes"] if not e.get("distilled")]
            for ep in pending:
                existing = [f["content"] for f in self._state["facts"]
                            if f["status"] == "active"]
                durable, _ = calibration_check(ep["content"], STATED, existing)
                res = self._distill(
                    ep["content"], episode=ep,
                    source_tag=STATED if durable and ep.get("source") == "user" else None)
                if res.get("ok"):
                    ep["distilled"] = True
                    distilled.append(res["fact"]["id"])
                else:
                    ep["reject_code"] = res.get("code", "")
                    ep["reject_count"] = int(ep.get("reject_count") or 0) + 1
                    if ep["reject_count"] >= 3:
                        ep["distilled"] = True
                    rejected.append({"episode_id": ep["id"], "code": res["code"]})

            active = [f for f in self._state["facts"] if f["status"] == "active"]
            by_tag: dict[str, list[dict]] = {}
            for f in active:
                for t in (f.get("tags") or ["general"]):
                    by_tag.setdefault(str(t), []).append(f)
            semantic = [
                {"topic": t, "count": len(rows),
                 "lines": [r["content"][:120] for r in rows[:5]]}
                for t, rows in sorted(by_tag.items())
            ]
            stale = [f["id"] for f in active
                     if f["source_tag"] != STATED
                     and (now - datetime.fromisoformat(f["created_at"])).days
                     >= self.stale_days]
            self._state["semantic"] = semantic
            self._state["last_dream"] = now.isoformat()
            self._audit("dream", distilled=len(distilled),
                        rejected=len(rejected), stale=len(stale))
            self._save()
            return {"ts": now.isoformat(), "last_dream": now.isoformat(),
                    "distilled": distilled,
                    "rejected": rejected, "semantic": semantic,
                    "stale_candidates": stale, "active_facts": len(active)}


def build_memory_jobs(store: MemorySovereigntyStore):
    """夜间 03:00 dreaming cron（写本机文件，按分级权限留审计）。"""
    from .proactive import CronJob

    if not isinstance(store, MemorySovereigntyStore):
        raise TypeError("store 需为 MemorySovereigntyStore")

    def _nightly():
        report = store.dream()
        if not report["distilled"] and not report["stale_candidates"]:
            return None
        has_stale = bool(report["stale_candidates"])
        return {
            "fingerprint": ":".join(report["distilled"]) or "memory_dream:stale",
            "title": "夜间记忆压缩",
            "text": f"夜间压缩完成：新增 {len(report['distilled'])} 条事实，"
                    f"待复核过期候选 {len(report['stale_candidates'])} 条。",
            "severity": "medium" if has_stale else "low",
            "actionable_next": ("复核过期候选" if has_stale else "查看记忆档案"),
        }

    return [CronJob("memory_dream", "0 3 * * *", _nightly,
                    permission="local_write", target="owner")]


_ACTIVE: MemorySovereigntyStore | None = None


def get_active() -> MemorySovereigntyStore | None:
    return _ACTIVE


def set_active(store: MemorySovereigntyStore | None):
    global _ACTIVE
    _ACTIVE = store
