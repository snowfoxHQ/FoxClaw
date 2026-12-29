"""跨天 Goal 状态机（长周期目标 · 执行预算 · 续接指令 · 停滞检测）。

个人级 Agent 的核心能力之一是把「盯几天到几周」的委托变成可续接的状态：
  · 目标拆成检查点，按状态机迁移（active / paused / completed / abandoned）；
  · 启动次数、动作数、日历天数三重预算，耗尽自动暂停而非无限跑；
  · 暂停后恢复注入续接指令（已完成步数 + 下一步 + 剩余预算），跨天不丢上下文；
  · 停滞/预算耗尽由主动调度 heartbeat 提醒，不改动认知主链。
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field, asdict
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from typing import Callable

_ALLOWED: dict[str, set[str]] = {
    "active": {"paused", "completed", "abandoned"},
    "paused": {"active", "abandoned"},
    "completed": set(),
    "abandoned": set(),
}
DEFAULT_BUDGET = {"max_runs": 7, "max_actions": 20, "max_days": 30}


def _today(clock: Callable[[], datetime]) -> _date:
    return clock().date()


def _parse_day(value) -> _date | None:
    if not value:
        return None
    try:
        return _date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _clamp_budget(budget: dict | None) -> dict:
    out = dict(DEFAULT_BUDGET)
    for k in out:
        if budget and k in budget:
            try:
                out[k] = max(1, int(budget[k]))
            except (TypeError, ValueError):
                pass
    return out


@dataclass
class Goal:
    id: str
    title: str
    description: str = ""
    target: str = "owner"
    status: str = "active"
    steps: list = field(default_factory=list)
    budget: dict = field(default_factory=lambda: dict(DEFAULT_BUDGET))
    used_runs: int = 1
    used_actions: int = 0
    created_at: str = ""
    updated_at: str = ""
    due_date: str = ""
    last_active_date: str = ""
    pause_reason: str = ""

    @property
    def done_steps(self) -> int:
        return sum(1 for s in self.steps if s.get("done"))

    @property
    def next_step(self) -> dict | None:
        return next((s for s in self.steps if not s.get("done")), None)

    def remaining_budget(self, today: _date | None = None) -> dict:
        today = today or _today(datetime.now)
        start = _parse_day(self.created_at)
        due = _parse_day(self.due_date)
        if due is None and start is not None:
            due = start + timedelta(days=self.budget["max_days"])
        days = max(0, (due - today).days) if due is not None else self.budget["max_days"]
        return {
            "runs": max(0, self.budget["max_runs"] - self.used_runs),
            "actions": max(0, self.budget["max_actions"] - self.used_actions),
            "days": days,
        }

    def to_dict(self, today: _date | None = None) -> dict:
        d = asdict(self)
        d.update(done_steps=self.done_steps,
                 next_step=self.next_step["title"] if self.next_step else "",
                 remaining_budget=self.remaining_budget(today))
        return d


class GoalStore:
    """线程安全、JSON 原子落盘的跨天目标仓库。"""

    def __init__(self, persist_path: str | Path | None = None,
                 clock: Callable[[], datetime] | None = None,
                 stall_days: int = 2):
        self.persist_path = Path(persist_path) if persist_path else None
        self.clock = clock or datetime.now
        self.stall_days = max(1, int(stall_days))
        self._lock = threading.RLock()
        self._goals: dict[str, Goal] = {}
        self._audit: list[dict] = []
        if self.persist_path and self.persist_path.exists():
            self._load()

    def _load(self):
        try:
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            for raw in data.get("goals", []):
                g = Goal(**raw)
                self._goals[g.id] = g
            self._audit = list(data.get("audit", []))[-200:]
        except Exception:
            pass

    def _save(self):
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            payload = {"goals": [asdict(g) for g in self._goals.values()],
                       "audit": self._audit[-200:]}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.persist_path)
        except OSError:
            pass

    def _dict(self, goal: Goal) -> dict:
        return goal.to_dict(today=_today(self.clock))

    def _audit_log(self, goal: Goal, action: str, **extra):
        self._audit.append({"ts": self.clock().isoformat(), "goal_id": goal.id,
                            "action": action, "status": goal.status, **extra})

    def _transition(self, goal: Goal, target: str, reason: str = ""):
        if target not in _ALLOWED[goal.status]:
            raise ValueError(f"非法状态迁移:{goal.status} -> {target}")
        goal.status = target
        goal.pause_reason = reason if target == "paused" else ""
        goal.updated_at = self.clock().isoformat()
        self._audit_log(goal, target, reason=reason)

    @staticmethod
    def _days_exhausted(goal: Goal, today: _date) -> bool:
        due = _parse_day(goal.due_date)
        start = _parse_day(goal.created_at)
        if due is None and start is not None:
            due = start + timedelta(days=goal.budget["max_days"])
        return due is not None and today > due

    def create(self, title: str, *, steps=None, budget=None, due_date=None,
               description: str = "", target: str = "owner") -> dict:
        title = str(title or "").strip()
        if not title:
            raise ValueError("目标标题不能为空")
        now = self.clock()
        raw = hashlib.sha256(f"{title}:{now.isoformat()}".encode()).hexdigest()[:10]
        goal = Goal(
            id=f"goal_{raw}", title=title, description=description,
            target=target, steps=[{"title": str(s).strip(), "done": False,
                                   "evidence": ""}
                                  for s in (steps or []) if str(s).strip()],
            budget=_clamp_budget(budget),
            created_at=now.isoformat(), updated_at=now.isoformat(),
            due_date=str(due_date or ""), last_active_date=now.date().isoformat(),
        )
        with self._lock:
            self._goals[goal.id] = goal
            self._audit_log(goal, "created")
            self._save()
            return self._dict(goal)

    def get(self, goal_id: str) -> dict | None:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            return self._dict(g) if g else None

    def list(self, status: str | None = None) -> list[dict]:
        with self._lock:
            return [self._dict(g) for g in self._goals.values()
                    if not status or g.status == status]

    def continuation(self, goal_id: str) -> str:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return ""
            rb = g.remaining_budget(_today(self.clock))
            return (f"续接「{g.title}」：已完成 {g.done_steps}/{len(g.steps)} 步；"
                    f"下一步：{g.next_step['title'] if g.next_step else '收尾确认'}；"
                    f"剩余预算：{rb['runs']} 次启动 / {rb['actions']} 次动作 / {rb['days']} 天。")

    def _check_budget(self, goal: Goal, today: _date) -> str | None:
        if goal.used_actions >= goal.budget["max_actions"] or self._days_exhausted(goal, today):
            self._transition(goal, "paused", "budget_exhausted")
            self._save()
            return "budget_exhausted"
        return None

    def record_progress(self, goal_id: str, step_index: int | None = None,
                        evidence: str = "") -> dict:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return {"ok": False, "code": "unknown_goal"}
            if g.status != "active":
                return {"ok": False, "code": "not_active", "status": g.status}
            today = _today(self.clock)
            exhausted = self._check_budget(g, today)
            if exhausted:
                return {"ok": False, "code": exhausted}
            if step_index is None:
                idx = next((i for i, s in enumerate(g.steps) if not s.get("done")), None)
            else:
                idx = int(step_index)
                if not (0 <= idx < len(g.steps)) or g.steps[idx].get("done"):
                    return {"ok": False, "code": "invalid_step"}
            if idx is None:
                return {"ok": False, "code": "no_open_step"}
            if g.used_actions + 1 > g.budget["max_actions"]:
                self._transition(g, "paused", "budget_exhausted")
                self._save()
                return {"ok": False, "code": "budget_exhausted"}
            g.steps[idx]["done"] = True
            if evidence:
                g.steps[idx]["evidence"] = str(evidence)[:300]
            g.used_actions += 1
            g.last_active_date = today.isoformat()
            g.updated_at = self.clock().isoformat()
            if g.done_steps == len(g.steps) and g.steps:
                self._transition(g, "completed")
            else:
                self._audit_log(g, "progress", step_index=idx)
            self._save()
            return {"ok": True, "goal": self._dict(g),
                    "continuation": self.continuation(g.id)}

    def pause(self, goal_id: str, reason: str = "") -> dict:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return {"ok": False, "code": "unknown_goal"}
            if g.status != "active":
                return {"ok": False, "code": "not_active", "status": g.status}
            self._transition(g, "paused", reason or "user_paused")
            self._save()
            return {"ok": True, "goal": self._dict(g)}

    def resume(self, goal_id: str, continuation: str | None = None) -> dict:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return {"ok": False, "code": "unknown_goal"}
            if g.status != "paused":
                return {"ok": False, "code": "not_paused", "status": g.status}
            today = _today(self.clock)
            if (g.used_runs >= g.budget["max_runs"]
                    or g.used_actions >= g.budget["max_actions"]
                    or self._days_exhausted(g, today)):
                self._transition(g, "abandoned", "budget_exhausted")
                self._save()
                return {"ok": False, "code": "budget_exhausted"}
            g.status = "active"
            g.pause_reason = ""
            g.used_runs += 1
            g.last_active_date = today.isoformat()
            g.updated_at = self.clock().isoformat()
            self._audit_log(g, "resumed")
            self._save()
            return {"ok": True, "goal": self._dict(g),
                    "continuation": continuation or self.continuation(g.id)}

    def extend_budget(self, goal_id: str, *, max_runs: int | None = None,
                      max_actions: int | None = None, max_days: int | None = None,
                      due_date: str | None = None) -> dict:
        """延长/补足目标预算；预算耗尽暂停的目标解除暂停恢复 active。"""
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return {"ok": False, "code": "unknown_goal"}
            if g.status in ("completed", "abandoned"):
                return {"ok": False, "code": "terminal", "status": g.status}
            budget = dict(g.budget)
            changed = False
            if max_runs is not None:
                budget["max_runs"] = max(int(budget["max_runs"]),
                                         int(max_runs), g.used_runs)
                changed = True
            if max_actions is not None:
                budget["max_actions"] = max(int(budget["max_actions"]),
                                            int(max_actions), g.used_actions)
                changed = True
            if max_days is not None:
                budget["max_days"] = max(int(budget["max_days"]), int(max_days))
                changed = True
            if due_date is not None:
                g.due_date = str(due_date or "")
                changed = True
            if not changed:
                return {"ok": False, "code": "empty_update"}
            g.budget = budget
            if g.status == "paused":
                g.status = "active"
                g.pause_reason = ""
            g.last_active_date = _today(self.clock).isoformat()
            g.updated_at = self.clock().isoformat()
            self._audit_log(g, "extended", budget=budget, due_date=g.due_date)
            self._save()
            return {"ok": True, "goal": self._dict(g)}

    def abandon(self, goal_id: str, reason: str = "") -> dict:
        with self._lock:
            g = self._goals.get(str(goal_id or ""))
            if g is None:
                return {"ok": False, "code": "unknown_goal"}
            if g.status in ("completed", "abandoned"):
                return {"ok": False, "code": "terminal", "status": g.status}
            self._transition(g, "abandoned", reason or "user_abandoned")
            self._save()
            return {"ok": True, "goal": self._dict(g)}

    def daily_plan(self, *, date: str | None = None) -> dict | None:
        day = date or _today(self.clock).isoformat()
        with self._lock:
            active = [g for g in self._goals.values() if g.status == "active"]
            if not active:
                return None
            lines = [f"跨天目标计划 {day}（{len(active)} 项进行中）"]
            for g in active:
                rb = g.remaining_budget(_today(self.clock))
                nxt = g.next_step["title"] if g.next_step else "收尾确认"
                lines.append(f"  · {g.title}：下一步「{nxt}」；"
                             f"进度 {g.done_steps}/{len(g.steps)}；"
                             f"剩余 {rb['runs']} 次启动 / {rb['actions']} 次动作")
            fp = hashlib.sha256(
                f"{day}:{','.join(sorted(g.id for g in active))}".encode()
            ).hexdigest()[:16]
            return {"date": day, "lines": lines, "fingerprint": fp,
                    "goals": [self._dict(g) for g in active]}

    def heartbeat_checks(self, *, target: str = "owner") -> list[dict]:
        today = _today(self.clock)
        out = []
        with self._lock:
            for g in self._goals.values():
                if g.status not in ("active", "paused"):
                    continue
                if g.status == "paused" and g.pause_reason == "budget_exhausted":
                    out.append({
                        "fingerprint": f"{g.id}:budget_exhausted",
                        "title": f"目标预算耗尽 · {g.title}",
                        "text": self.continuation(g.id) + " 请确认延长预算或收尾。",
                        "severity": "high", "actionable_next": "延长预算或放弃该目标",
                        "permission": "read_only", "target": g.target or target,
                    })
                    continue
                if g.status == "active":
                    last = _parse_day(g.last_active_date)
                    stalled = (today - last).days >= self.stall_days if last else False
                    due = _parse_day(g.due_date)
                    overdue = due is not None and today > due
                    if stalled or overdue:
                        key = "overdue" if overdue else "stalled"
                        out.append({
                            "fingerprint": f"{g.id}:{key}:{g.last_active_date}",
                            "title": f"目标{'逾期' if overdue else '停滞'} · {g.title}",
                            "text": self.continuation(g.id),
                            "severity": "high" if overdue else "medium",
                            "actionable_next": "继续推进或暂停该目标",
                            "permission": "read_only", "target": g.target or target,
                        })
        return out

    def status(self) -> dict:
        with self._lock:
            by_status: dict[str, int] = {}
            for g in self._goals.values():
                by_status[g.status] = by_status.get(g.status, 0) + 1
            return {"total": len(self._goals), "by_status": by_status,
                    "audit": list(self._audit[-20:])}


def build_goal_jobs(store: GoalStore, *, target: str = "owner"):
    """把跨天目标仓库接成早间计划 cron + 停滞/预算 heartbeat 巡检。"""
    from .proactive import CronJob

    if not isinstance(store, GoalStore):
        raise TypeError("store 需为 GoalStore")

    def _daily():
        plan = store.daily_plan()
        if plan is None:
            return None
        return {"fingerprint": plan["fingerprint"], "title": "跨天目标计划",
                "text": "\n".join(plan["lines"]), "severity": "medium",
                "actionable_next": "按计划推进今日目标"}

    return ([CronJob("goal_daily_plan", "0 8 * * *", _daily,
                     permission="read_only", target=target)],
            [("goal_watch", lambda: store.heartbeat_checks(target=target))])


_ACTIVE: GoalStore | None = None


def get_active() -> GoalStore | None:
    return _ACTIVE


def set_active(store: GoalStore | None):
    global _ACTIVE
    _ACTIVE = store
