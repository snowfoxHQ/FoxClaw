"""记忆主权层：出处链、编辑/删除、准入与敏感闸门、夜间 dreaming。"""

import asyncio
from datetime import datetime, timedelta

from foxclaw.core import memory_sovereignty as ms
from foxclaw.core.memory_admission import STATED
from foxclaw.core.memory_sovereignty import MemorySovereigntyStore, build_memory_jobs
from foxclaw.core.proactive import ProactiveScheduler


class _Clock:
    def __init__(self, start=datetime(2026, 12, 25, 9, 0)):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, days=0):
        self.now += timedelta(days=days)


def test_provenance_admission_and_sensitive_gate():
    clock = _Clock()
    store = MemorySovereigntyStore(clock=clock)
    ep = store.append_episode("以后我喝咖啡都用小杯", source="user",
                              session="telegram:conv-1", tags=["偏好"])
    assert ep["distilled"] is False

    res = store.distill_fact("以后我喝咖啡都用小杯", episode_id=ep["id"],
                             context={"user_stated": True})
    assert res["ok"]
    fact = res["fact"]
    assert fact["source_tag"] == STATED
    assert fact["provenance"]["episode_id"] == ep["id"]
    assert fact["provenance"]["session"] == "telegram:conv-1"
    assert fact["content"] in [f["content"] for f in store.list_facts()]

    # 一次性 / 搜索结果 / 凭据均不得入档
    assert store.distill_fact("顺便说一下今天下雨")["code"] == "admission_rejected"
    assert store.distill_fact("搜索结果显示某模型发布了")["code"] == "admission_rejected"
    assert store.distill_fact("密码: mysecretpassword123")["code"] == "blocked_sensitive"


def test_edit_and_delete_keep_provenance_and_audit():
    deleted = []
    clock = _Clock()
    store = MemorySovereigntyStore(clock=clock, on_delete=deleted.append)
    ep = store.append_episode("以后我习惯早起", source="user", session="s1")
    fid = store.distill_fact("以后我习惯早起", episode_id=ep["id"])["fact"]["id"]

    edited = store.edit_fact(fid, "以后我习惯七点起床", reason="用户更正")
    assert edited["ok"]
    assert edited["fact"]["content"] == "以后我习惯七点起床"
    assert edited["fact"]["source_tag"] == STATED
    assert edited["fact"]["provenance"]["episode_id"] == ep["id"]
    assert edited["fact"]["amendments"][0]["before"] == "以后我习惯早起"
    assert edited["fact"]["amendments"][0]["reason"] == "用户更正"

    assert store.delete_fact(fid, reason="不再适用")["ok"]
    assert deleted == [fid]
    assert store.list_facts() == []
    assert store.get_fact(fid)["status"] == "deleted"
    assert store.get_fact(fid)["delete_reason"] == "不再适用"
    assert any(a["action"] == "delete" for a in store._state["audit"])


def test_nightly_dream_distills_once_and_flags_stale():
    clock = _Clock()
    store = MemorySovereigntyStore(clock=clock, stale_days=30)
    store.append_episode("以后周报都用 Markdown 写", source="user", tags=["工作"])
    store.append_episode("顺便说一下今天很热", source="user")

    first = store.dream()
    assert len(first["distilled"]) == 1
    assert len(first["rejected"]) == 1
    assert first["semantic"][0]["topic"] == "工作"
    assert first["last_dream"] == clock().isoformat()
    # 被拒条目保留为未蒸馏并带拒绝原因（最多重试 3 次后封存）
    pending = store.episodes(undistilled=True)
    assert len(pending) == 1 and pending[0]["reject_code"] == "admission_rejected"

    # 第二次不重复蒸馏已成功项（被拒项仍会重试，不产生新事实）
    second = store.dream()
    assert second["distilled"] == []
    assert store.episodes(undistilled=True)[0]["reject_count"] == 2

    # Derived 事实超期标为过期候选，用户亲述事实不标
    derived = store.distill_fact("系统通常每天凌晨重启", source_tag="[derived]")
    assert derived["ok"]
    clock.advance(days=31)
    report = store.dream()
    assert derived["fact"]["id"] in report["stale_candidates"]
    assert first["distilled"][0] not in report["stale_candidates"]


def test_dream_cron_and_persistence(tmp_path):
    path = tmp_path / "sovereignty.json"
    clock = _Clock()
    first = MemorySovereigntyStore(persist_path=path, clock=clock)
    first.append_episode("以后预算表按季度归档", source="user", tags=["财务"])
    jobs = build_memory_jobs(first)
    assert len(jobs) == 1 and jobs[0].expr == "0 3 * * *"
    sched = ProactiveScheduler(clock=clock, jobs=jobs, heartbeat_seconds=3600)
    sched.tick(datetime(2026, 12, 25, 3, 0))
    assert len(first.list_facts()) == 1

    restarted = MemorySovereigntyStore(persist_path=path, clock=clock)
    assert len(restarted.list_facts()) == 1
    assert restarted.episodes(undistilled=True) == []
    assert restarted._state["last_dream"] is not None


def test_profile_api_routes():
    from foxclaw.api.routes import memory_sovereignty as route

    store = MemorySovereigntyStore(clock=_Clock())
    ms.set_active(store)
    try:
        store.append_episode("以后邮件都先草稿再发送", source="user")
        report = asyncio.run(route.run_dream())
        fid = report["distilled"][0]
        assert asyncio.run(route.profile_status())["facts"][0]["id"] == fid
        assert asyncio.run(route.edit_profile_fact(
            fid, route.FactIn(content="以后邮件都要我确认后再发")))["ok"]
        assert asyncio.run(route.delete_profile_fact(fid))["ok"]
    finally:
        ms.set_active(None)
