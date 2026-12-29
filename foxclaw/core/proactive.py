"""主动调度器（cron + heartbeat · 事件去重 · 静音时段 · 分级权限）。

个人级 Agent 的主动性标准形态：
  · cron —— 精确时刻触发（如每日 09:00 财务简报）；
  · heartbeat —— 低频环境巡检（默认 2h），批处理多个确定性信号源；
  · 分诊 —— 只有能给出可执行下一步才主动开口，否则 ignore/log；
  · 指纹去重 + 静音时段 + 人在场避让；
  · 分级权限 —— 只读直做、写本机留审计、对外触达必须经 confirm_nonce 确认。

默认开启（FOXCLAW_PROACTIVE=0 关闭），不改动认知主链。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .confirm_nonce import ConfirmationBroker

DEFAULT_HEARTBEAT_SECONDS = 7200
DEDUP_COOLDOWN_SECONDS = 86400
MAX_FINGERPRINTS = 200
MAX_AUDIT = 200


def _parse_field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            raise ValueError("cron 字段为空")
        step = 1
        if "/" in part:
            base, s = part.split("/", 1)
            step = int(s)
            if step <= 0:
                raise ValueError("cron 步长必须为正")
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(base)
        if start < lo or end > hi or start > end:
            raise ValueError(f"cron 字段越界:{part}")
        out.update(range(start, end + 1, step))
    return out


class CronExpr:
    """五字段 cron：分 时 日 月 周（周 0=周日..6=周六，标准 cron 口径）。"""

    def __init__(self, expr: str):
        parts = str(expr).split()
        if len(parts) != 5:
            raise ValueError("cron 需 5 个字段:分 时 日 月 周")
        self.expr = " ".join(parts)
        self.minutes = _parse_field(parts[0], 0, 59)
        self.hours = _parse_field(parts[1], 0, 23)
        self.days = _parse_field(parts[2], 1, 31)
        self.months = _parse_field(parts[3], 1, 12)
        self.weekdays = _parse_field(parts[4], 0, 6)

    def matches(self, dt: datetime) -> bool:
        return (dt.minute in self.minutes and dt.hour in self.hours
                and dt.day in self.days and dt.month in self.months
                and (dt.weekday() + 1) % 7 in self.weekdays)

    def next_run(self, after: datetime) -> datetime:
        cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(366 * 1440):
            if self.matches(cur):
                return cur
            cur += timedelta(minutes=1)
        raise ValueError(f"cron 表达式一年内无匹配:{self.expr}")


@dataclass
class CronJob:
    id: str
    expr: str
    handler: Callable[[], dict | None]
    permission: str = "read_only"
    target: str = "owner"
    enabled: bool = True

    def to_dict(self) -> dict:
        return {"id": self.id, "expr": self.expr, "permission": self.permission,
                "target": self.target, "enabled": self.enabled}


def _fingerprint(source: str, key: str) -> str:
    return hashlib.sha256(f"{source}:{key}".encode()).hexdigest()[:16]


class ProactiveScheduler:
    """确定性主动调度；可注入 clock / checks / notifier 以便离线验证。

    notifier(text, target) 仅用于向机主本人投递主动消息；任何对外触达走
    ``request_outbound`` → ``confirm_outbound``，由 confirm_nonce 把关。
    """

    def __init__(self, *, persist_path: str | Path | None = None,
                 clock: Callable[[], datetime] | None = None,
                 heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS,
                 quiet_hours: tuple[int, int] | None = None,
                 presence=None, broker: ConfirmationBroker | None = None,
                 notifier: Callable[[str, str], Any] | None = None,
                 checks: list[tuple[str, Callable[[], list[dict]]]] | None = None,
                 jobs: list[CronJob] | None = None,
                 session: str = "proactive"):
        self.persist_path = Path(persist_path) if persist_path else None
        self.clock = clock or datetime.now
        self.heartbeat_seconds = max(60, int(heartbeat_seconds))
        self.quiet_hours = quiet_hours
        self.presence = presence
        self.broker = broker if broker is not None else ConfirmationBroker()
        self.notifier = notifier
        self.checks = list(checks or [])
        self.jobs: dict[str, CronJob] = {j.id: j for j in (jobs or [])}
        self.session = session
        self._lock = threading.RLock()
        self._state: dict = {
            "fingerprints": {}, "last_heartbeat": None, "last_cron": {},
            "pending": {}, "audit": [],
        }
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

    def _audit(self, now: datetime, kind: str, **fields):
        rec = {"ts": now.isoformat(), "kind": kind, **fields}
        self._state["audit"].append(rec)
        self._state["audit"] = self._state["audit"][-MAX_AUDIT:]

    @staticmethod
    def _is_quiet(now: datetime, quiet_hours: tuple[int, int] | None) -> bool:
        if not quiet_hours:
            return False
        start, end = quiet_hours
        return (start <= now.hour or now.hour < end) if start > end \
            else (start <= now.hour < end)

    def _gate(self, now: datetime, target: str) -> str | None:
        if self._is_quiet(now, self.quiet_hours):
            return "quiet_hours"
        if self.presence is not None and self.presence.attended(target):
            return "user_attended"
        return None

    def _seen(self, fp: str, now: datetime) -> bool:
        ts = self._state["fingerprints"].get(fp)
        if ts is None:
            return False
        try:
            return (now - datetime.fromisoformat(ts)).total_seconds() < DEDUP_COOLDOWN_SECONDS
        except (TypeError, ValueError):
            return False

    def _mark(self, fp: str, now: datetime):
        fps = self._state["fingerprints"]
        fps[fp] = now.isoformat()
        if len(fps) > MAX_FINGERPRINTS:
            for k in sorted(fps, key=lambda x: fps[x])[:len(fps) - MAX_FINGERPRINTS]:
                fps.pop(k, None)

    def set_notifier(self, notifier: Callable[[str, str], Any] | None):
        """外部渠道装配后挂接投递函数（Foxclaw 实例不持有 ChannelRegistry）。"""
        self.notifier = notifier

    def _deliver(self, text: str, target: str) -> bool:
        if self.notifier is None:
            return False
        try:
            return bool(self.notifier(text, target))
        except Exception:
            return False

    def _emit(self, signal: dict, now: datetime) -> dict:
        """分诊单条巡检信号：去重 → 可执行性 → 静音/在场 → 分级动作。"""
        source = str(signal.get("source") or "signal")
        key = str(signal.get("fingerprint") or signal.get("title") or "")
        fp = _fingerprint(source, key)
        title = str(signal.get("title") or "")
        text = str(signal.get("text") or title)
        severity = str(signal.get("severity") or "low")
        actionable = str(signal.get("actionable_next") or "")
        permission = str(signal.get("permission") or "read_only")
        target = str(signal.get("target") or "owner")

        if not actionable and severity != "high":
            self._audit(now, "ignore", source=source, fingerprint=fp, title=title)
            return {"status": "ignore", "fingerprint": fp}
        if self._seen(fp, now):
            self._audit(now, "deduped", source=source, fingerprint=fp, title=title)
            return {"status": "deduped", "fingerprint": fp}
        gate = self._gate(now, target)
        if gate:
            self._audit(now, "suppressed", source=source, fingerprint=fp,
                        title=title, reason=gate)
            return {"status": "log", "fingerprint": fp, "reason": gate}
        if permission == "outbound":
            req = self.request_outbound(
                now, str(signal.get("action") or source),
                dict(signal.get("args") or {}), text, target,
                session=str(signal.get("session") or ""), fingerprint=fp)
            return {"status": "pending_confirmation", "fingerprint": fp,
                    "confirm_nonce": req.get("confirm_nonce")}
        delivered = self._deliver(text, target)
        if delivered:
            self._mark(fp, now)
        status = "notify" if delivered else "log"
        self._audit(now, status, source=source, fingerprint=fp, title=title,
                    permission=permission)
        return {"status": status, "fingerprint": fp}

    def request_outbound(self, now: datetime, action: str, args: dict,
                         text: str, target: str, session: str = "",
                         fingerprint: str = "") -> dict:
        """对外触达只签发确认码，绝不自动执行。"""
        # 主动触发时没有活跃会话，nonce 不绑会话，便于渠道或 HTTP 任一端确认；
        # 动作与参数指纹仍由 ConfirmationBroker 严格校验。
        issued = self.broker.issue(session or "", action, args)
        nonce = issued["nonce"]
        with self._lock:
            # 清理过期 pending，并限制积压上限。
            now_ts = time.time()
            pending = self._state["pending"]
            for key in [k for k, v in pending.items()
                        if float(v.get("expires_at") or 0) <= now_ts]:
                pending.pop(key, None)
            while len(pending) >= 200:
                oldest = min(pending.values(), key=lambda x: x.get("issued", ""))
                pending.pop(oldest.get("nonce", ""), None)
            pending[nonce] = {
                "action": action, "args": args, "text": text,
                "target": target, "session": session or "",
                "issued": now.isoformat(), "fingerprint": fingerprint,
                "expires_at": issued["expires_at"],
            }
            self._audit(now, "pending_confirmation", action=action, nonce=nonce)
            self._save()
        return {"ok": True, "confirm_nonce": nonce, "action": action,
                "text": text, "expires_at": issued["expires_at"]}

    def _drop_expired_pending(self, now_ts: float) -> None:
        pending = self._state.get("pending") or {}
        for key in [k for k, v in pending.items()
                    if float(v.get("expires_at") or 0) <= now_ts]:
            pending.pop(key, None)

    def pending_outbound(self, nonce: str) -> dict | None:
        """供 ChannelConfirmHandler.pending_lookup 复用。"""
        with self._lock:
            self._drop_expired_pending(time.time())
            rec = self._state["pending"].get(str(nonce or ""))
            return dict(rec) if rec else None

    def on_confirmed(self, nonce: str) -> dict:
        """确认码已由渠道确认处理器消费后，投递已登记的对外动作。"""
        with self._lock:
            rec = self._state["pending"].pop(str(nonce or ""), None)
            if rec is None:
                return {"ok": False, "code": "unknown_pending"}
            delivered = self._deliver(rec["text"], rec["target"])
            if rec.get("fingerprint"):
                self._mark(rec["fingerprint"], self.clock())
            self._audit(self.clock(), "outbound_confirmed", action=rec["action"],
                        nonce=nonce, delivered=delivered)
            self._save()
            return {"ok": True, "delivered": delivered, "action": rec["action"]}

    def confirm_outbound(self, nonce: str, session: str = "") -> dict:
        """确认码校验通过后，才投递已登记的对外动作（HTTP 入口）。"""
        with self._lock:
            self._drop_expired_pending(time.time())
            rec = self._state["pending"].get(str(nonce or ""))
            if rec is None:
                return {"ok": False, "code": "unknown_pending"}
            ok, reason = self.broker.consume(
                session or rec.get("session") or "", nonce,
                action=rec["action"], args=rec["args"])
            if not ok:
                return {"ok": False, "code": reason}
            return self.on_confirmed(nonce)

    def run_job(self, job_id: str, now: datetime | None = None) -> dict:
        now = now or self.clock()
        job = self.jobs.get(job_id)
        if job is None or not job.enabled:
            return {"ok": False, "code": "unknown_job"}
        expr = CronExpr(job.expr)
        result = job.handler()
        with self._lock:
            self._state["last_cron"][job_id] = now.strftime("%Y-%m-%d %H:%M")
            if isinstance(result, dict) and result.get("text"):
                fp = _fingerprint("cron:" + job_id,
                                  str(result.get("fingerprint") or job_id))
                output = self._emit({"source": "cron:" + job_id,
                                     "fingerprint": fp,
                                     "title": str(result.get("title") or job_id),
                                     "text": result["text"],
                                     "severity": result.get("severity", "low"),
                                     "actionable_next": result.get("actionable_next", ""),
                                     "permission": job.permission,
                                     "target": job.target}, now)
            else:
                output = {"status": "ran"}
            self._audit(now, "cron", job_id=job_id, expr=expr.expr,
                        permission=job.permission, status=output.get("status"))
            self._save()
        return {"ok": True, "job_id": job_id, "output": output,
                "next_run": expr.next_run(now).isoformat()}

    def heartbeat(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        results = []
        for name, check in self.checks:
            try:
                signals = check() or []
            except Exception as e:
                self._audit(now, "check_error", source=name, error=str(e)[:200])
                continue
            for sig in signals:
                if isinstance(sig, dict):
                    sig.setdefault("source", name)
                    results.append(self._emit(sig, now))
        with self._lock:
            self._state["last_heartbeat"] = now.isoformat()
            self._audit(now, "heartbeat", signals=len(results))
            self._save()
        return {"ts": now.isoformat(), "signals": results}

    def tick(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        ran = []
        stamp = now.strftime("%Y-%m-%d %H:%M")
        for job_id, job in self.jobs.items():
            if not job.enabled or not CronExpr(job.expr).matches(now):
                continue
            if self._state["last_cron"].get(job_id) == stamp:
                continue
            ran.append(self.run_job(job_id, now))
        last = self._state.get("last_heartbeat")
        elapsed = None
        if last:
            try:
                elapsed = (now - datetime.fromisoformat(last)).total_seconds()
            except (TypeError, ValueError):
                elapsed = None
        hb = None
        if elapsed is None or elapsed >= self.heartbeat_seconds:
            hb = self.heartbeat(now)
        return {"ts": now.isoformat(), "cron_runs": ran,
                "heartbeat": hb, "quiet": self._is_quiet(now, self.quiet_hours)}

    def status(self) -> dict:
        with self._lock:
            return {
                "jobs": [j.to_dict() for j in self.jobs.values()],
                "last_heartbeat": self._state.get("last_heartbeat"),
                "last_cron": dict(self._state.get("last_cron") or {}),
                "pending_confirmations": len(self._state.get("pending") or {}),
                "fingerprints": len(self._state.get("fingerprints") or {}),
                "audit": list(self._state.get("audit") or [])[-20:],
            }


_ACTIVE: ProactiveScheduler | None = None


def get_active() -> ProactiveScheduler | None:
    return _ACTIVE


def set_active(scheduler: ProactiveScheduler | None):
    global _ACTIVE
    _ACTIVE = scheduler


def build_finance_jobs(brief_store, *, target: str = "owner") -> tuple[list[CronJob], list[tuple[str, Callable]]]:
    """把 DailyBriefStore 接成 cron 日报 + heartbeat 待办巡检。"""
    from ..finance.daily_brief import DailyBriefStore

    if not isinstance(brief_store, DailyBriefStore):
        raise TypeError("brief_store 需为 DailyBriefStore")

    built_day = {"day": ""}

    def _refresh_brief():
        today = datetime.now().strftime("%Y-%m-%d")
        if built_day["day"] != today:
            brief_store.build()
            built_day["day"] = today

    def _daily():
        brief = brief_store.build()
        built_day["day"] = datetime.now().strftime("%Y-%m-%d")
        high = [i["id"] for i in brief["items"] if i["status"] == "pending"
                and i["severity"] == "high"]
        if not high:
            return None
        return {
            "fingerprint": ":".join(sorted(high)),
            "title": "财务每日简报",
            "text": "\n".join(brief["lines"]),
            "severity": "high",
            "actionable_next": "确认待办队列中的高风险建议",
        }

    def _pending_check() -> list[dict]:
        _refresh_brief()
        items = [i for i in brief_store.pending_items() if i["severity"] == "high"]
        if not items:
            return []
        return [{
            "fingerprint": ":".join(sorted(i["id"] for i in items)),
            "title": "财务待确认待办",
            "text": "待确认高风险事项：" + "；".join(i["title"] for i in items[:3]),
            "severity": "high",
            "actionable_next": "在财务待办队列逐项批准或驳回",
            "permission": "read_only",
            "target": target,
        }]

    return ([CronJob("finance_daily_brief", "0 9 * * *", _daily,
                     permission="read_only", target=target)],
            [("finance_pending", _pending_check)])
