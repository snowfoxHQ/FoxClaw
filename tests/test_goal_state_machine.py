"""跨天 Goal 状态机：检查点、执行预算、续接指令、停滞提醒与持久化。"""

import asyncio
from datetime import datetime, timedelta

import pytest

from foxclaw.core import goals
from foxclaw.core.goals import GoalStore, build_goal_jobs
from foxclaw.core.proactive import ProactiveScheduler


class _Clock:
    def __init__(self, start=datetime(2026, 12, 25, 9, 0)):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, days=0, hours=0):
        self.now += timedelta(days=days, hours=hours)


def test_progress_completion_and_illegal_transitions():
    clock = _Clock()
    store = GoalStore(clock=clock)
    g = store.create("完成季度复盘", steps=["汇总数据", "写结论"],
                     budget={"max_actions": 3})
    gid = g["id"]
    assert g["status"] == "active" and g["next_step"] == "汇总数据"

    r1 = store.record_progress(gid, evidence="已导出")
    assert r1["ok"] and r1["goal"]["done_steps"] == 1
    assert r1["goal"]["next_step"] == "写结论"
    assert r1["goal"]["steps"][0]["evidence"] == "已导出"

    r2 = store.record_progress(gid)
    assert r2["ok"] and r2["goal"]["status"] == "completed"
    assert store.record_progress(gid)["code"] == "not_active"
    assert store.pause(gid)["code"] == "not_active"
    assert store.abandon(gid)["code"] == "terminal"


def test_budget_exhaustion_auto_pauses_and_resume_continuation():
    clock = _Clock()
    store = GoalStore(clock=clock, stall_days=2)
    g = store.create("跨天学习", steps=["读第1章", "读第2章", "读第3章"],
                     budget={"max_actions": 2, "max_runs": 2, "max_days": 10})
    gid = g["id"]
    assert store.record_progress(gid)["ok"]
    assert store.record_progress(gid)["ok"]
    blocked = store.record_progress(gid)
    assert blocked["code"] == "budget_exhausted"
    assert store.get(gid)["status"] == "paused"
    assert store.get(gid)["pause_reason"] == "budget_exhausted"

    # 预算耗尽不能靠 resume 恢复，只能明确放弃或延长预算
    assert store.resume(gid)["code"] == "budget_exhausted"
    assert store.get(gid)["status"] == "abandoned"


def test_cross_day_pause_resume_carries_continuation():
    clock = _Clock()
    store = GoalStore(clock=clock, stall_days=2)
    g = store.create("整理电子书", steps=["分类", "蒸馏", "归档"],
                     budget={"max_runs": 2, "max_actions": 10, "max_days": 7})
    gid = g["id"]
    store.record_progress(gid)
    clock.advance(days=1)
    assert store.pause(gid, "明日继续")["ok"]
    assert store.record_progress(gid)["code"] == "not_active"

    clock.advance(days=1)
    resumed = store.resume(gid)
    assert resumed["ok"]
    text = resumed["continuation"]
    assert "整理电子书" in text and "已完成 1/3 步" in text and "蒸馏" in text
    assert "次启动" in text and "次动作" in text
    assert resumed["goal"]["used_runs"] == 2
    assert store.resume(gid)["code"] == "not_paused"

    # 启动次数预算耗尽 → 放弃而非无限续接
    store.pause(gid)
    assert store.resume(gid)["code"] == "budget_exhausted"
    assert store.get(gid)["status"] == "abandoned"


def test_daily_plan_stall_detection_and_proactive_integration():
    clock = _Clock()
    store = GoalStore(clock=clock, stall_days=2)
    store.create("写年度报告", steps=["提纲", "初稿", "校对"],
                 budget={"max_runs": 5, "max_actions": 10, "max_days": 30})
    sent = []
    jobs, checks = build_goal_jobs(store)
    sched = ProactiveScheduler(
        clock=clock, jobs=jobs, checks=checks, heartbeat_seconds=3600,
        notifier=lambda text, target: sent.append(text) or True,
    )
    # 08:00 cron 触发当日计划
    out = sched.tick(datetime(2026, 12, 25, 8, 0))
    assert out["cron_runs"] and out["cron_runs"][0]["output"]["status"] == "notify"
    assert "写年度报告" in sent[-1]
    assert len(sent) == 1

    # 停滞 2 天后 heartbeat 提醒并附续接指令
    clock.advance(days=2, hours=2)
    out = sched.tick()
    statuses = [s["status"] for s in out["heartbeat"]["signals"]]
    assert "notify" in statuses
    assert any("续接" in t for t in sent)
    assert len(sent) == 2
    # 同状态同指纹不重复打扰
    clock.advance(hours=2)
    out = sched.tick()
    assert all(s["status"] in ("deduped", "ignore") for s in out["heartbeat"]["signals"])
    assert len(sent) == 2


def test_persistence_across_restart(tmp_path):
    path = tmp_path / "goals.json"
    clock = _Clock()
    first = GoalStore(persist_path=path, clock=clock)
    g = first.create("持续目标", steps=["A", "B"], budget={"max_runs": 3})
    first.record_progress(g["id"])
    first.pause(g["id"], "跨天")

    restarted = GoalStore(persist_path=path, clock=clock)
    assert restarted.get(g["id"])["status"] == "paused"
    assert restarted.get(g["id"])["done_steps"] == 1
    clock.advance(days=1)
    assert "已完成 1/2 步" in restarted.resume(g["id"])["continuation"]
    assert restarted.status()["by_status"] == {"active": 1}


def test_remaining_budget_days_and_extend_budget():
    clock = _Clock()
    store = GoalStore(clock=clock)
    g = store.create("预算目标", steps=["a", "b", "c"],
                     budget={"max_actions": 1, "max_runs": 1, "max_days": 3})
    gid = g["id"]
    assert g["remaining_budget"]["days"] == 3
    store.record_progress(gid)
    clock.advance(days=1)
    # 剩余天数按创建/到期计算，不因进度更新被重置
    assert store.get(gid)["remaining_budget"]["days"] == 2
    clock.advance(days=1)
    blocked = store.record_progress(gid)
    assert blocked["code"] == "budget_exhausted"
    # 延长预算后自动恢复 active
    ext = store.extend_budget(gid, max_actions=3, max_runs=2, max_days=10)
    assert ext["ok"] and ext["goal"]["status"] == "active"
    assert store.record_progress(gid)["ok"]


def test_goal_api_routes(monkeypatch):
    from foxclaw.api.routes import goals as route

    store = GoalStore(clock=_Clock())
    goals.set_active(store)
    try:
        created = asyncio.run(route.create_goal(route.GoalIn(
            title="API 目标", steps=["一", "二"])))
        gid = created["id"]
        assert asyncio.run(route.list_goals())["goals"][0]["id"] == gid
        assert asyncio.run(route.goal_progress(gid, route.ProgressIn()))["ok"]
        assert asyncio.run(route.goal_pause(gid, route.ReasonIn(reason="等")))["ok"]
        assert asyncio.run(route.goal_resume(gid))["ok"]
        assert asyncio.run(route.goal_abandon(gid, route.ReasonIn()))["goal"]["status"] == "abandoned"
    finally:
        goals.set_active(None)

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        asyncio.run(route.list_goals())
