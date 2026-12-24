"""主动调度：cron/heartbeat、去重、静音/在场避让、对外确认闭环。"""

from datetime import datetime, timedelta

import pytest

from foxclaw.channels import OutboundMessage, SendResult
from foxclaw.channels.confirm import ChannelConfirmHandler
from foxclaw.core import proactive
from foxclaw.core.confirm_nonce import ConfirmationBroker
from foxclaw.core.proactive import CronExpr, CronJob, ProactiveScheduler
from foxclaw.finance import FinanceRuntime
from foxclaw.finance.daily_brief import DailyBriefStore


def test_cron_expr_parse_and_next_run():
    expr = CronExpr("0 9 * * 1-5")
    assert expr.matches(datetime(2026, 12, 25, 9, 0))  # 周五
    assert not expr.matches(datetime(2026, 12, 26, 9, 0))  # 周六
    assert not expr.matches(datetime(2026, 12, 25, 9, 1))
    assert expr.next_run(datetime(2026, 12, 25, 9, 0)) == datetime(2026, 12, 28, 9, 0)
    assert len(CronExpr("*/15 * * * *").minutes) == 4
    with pytest.raises(ValueError):
        CronExpr("99 * * * *")


def test_cron_runs_once_per_minute_and_dedups_notification():
    sent = []

    def _daily():
        return {"fingerprint": "high-1", "title": "日报", "text": "有 1 项高风险待确认",
                "severity": "high", "actionable_next": "去确认"}

    sched = ProactiveScheduler(
        jobs=[CronJob("daily", "0 9 * * *", _daily)],
        notifier=lambda text, target: sent.append((text, target)) or True,
        heartbeat_seconds=7200,
    )
    t0 = datetime(2026, 12, 25, 9, 0)
    out1 = sched.tick(t0)
    out2 = sched.tick(t0)
    assert len(out1["cron_runs"]) == 1
    assert out2["cron_runs"] == []
    assert len(sent) == 1
    # 24h 去重窗口内同指纹不重复；满 24h 后日报可再次提醒
    again = sched.run_job("daily", t0 + timedelta(minutes=1))
    assert again["output"]["status"] == "deduped"
    assert len(sent) == 1
    sched.tick(t0 + timedelta(days=1))
    assert len(sent) == 2


def test_heartbeat_triage_dedup_quiet_hours_and_attended():
    sent = []
    sig = {"fingerprint": "f1", "title": "待确认", "text": "有高风险待办",
           "severity": "high", "actionable_next": "去确认", "target": "owner"}

    sched = ProactiveScheduler(
        checks=[("src", lambda: [sig])],
        notifier=lambda text, target: sent.append(text) or True,
        heartbeat_seconds=60,
    )
    assert sched.tick(datetime(2026, 12, 25, 10, 0))["heartbeat"]["signals"][0]["status"] == "notify"
    assert len(sent) == 1
    # 1 分钟后同指纹去重
    assert sched.tick(datetime(2026, 12, 25, 10, 1))["heartbeat"]["signals"][0]["status"] == "deduped"
    assert len(sent) == 1

    quiet = ProactiveScheduler(
        checks=[("src", lambda: [sig])],
        notifier=lambda text, target: sent.append(text) or True,
        quiet_hours=(22, 8), heartbeat_seconds=60,
    )
    assert quiet.tick(datetime(2026, 12, 25, 23, 0))["heartbeat"]["signals"][0]["reason"] == "quiet_hours"
    assert len(sent) == 1

    class Attended:
        def attended(self, session_id):
            return True

    busy = ProactiveScheduler(
        checks=[("src", lambda: [sig])],
        notifier=lambda text, target: sent.append(text) or True,
        presence=Attended(), heartbeat_seconds=60,
    )
    assert busy.tick(datetime(2026, 12, 25, 10, 0))["heartbeat"]["signals"][0]["reason"] == "user_attended"
    assert len(sent) == 1

    # 无可执行下一步的 info 信号直接 ignore
    noisy = ProactiveScheduler(
        checks=[("src", lambda: [{"fingerprint": "n", "severity": "info", "title": "噪声"}])],
        notifier=lambda text, target: sent.append(text) or True,
        heartbeat_seconds=60,
    )
    assert noisy.tick(datetime(2026, 12, 25, 10, 0))["heartbeat"]["signals"][0]["status"] == "ignore"
    assert len(sent) == 1


def test_outbound_requires_confirm_nonce_and_reuses_channel_handler():
    sent = []
    broker = ConfirmationBroker()
    sched = ProactiveScheduler(
        broker=broker,
        notifier=lambda text, target: sent.append(text) or True,
        checks=[("src", lambda: [{
            "fingerprint": "out-1", "title": "通知他人", "text": "给 A 发改期消息",
            "severity": "high", "actionable_next": "确认后发送",
            "permission": "outbound", "action": "send_message",
            "args": {"to": "A", "body": "改期"}, "target": "owner",
        }])],
        heartbeat_seconds=60,
    )
    first = sched.tick(datetime(2026, 12, 25, 10, 0))["heartbeat"]["signals"][0]
    assert first["status"] == "pending_confirmation"
    assert sent == []  # 绝不自动对外触达

    nonce = first["confirm_nonce"]
    handler = ChannelConfirmHandler(broker, sched.pending_outbound)
    parsed = handler.parse_nonce(f"确认: {nonce}")
    assert parsed == nonce
    assert sched.confirm_outbound(nonce)["ok"] is True
    assert sent == ["给 A 发改期消息"]
    assert sched.confirm_outbound(nonce)["code"] == "unknown_pending"


def test_state_survives_restart(tmp_path):
    path = tmp_path / "proactive.json"
    sent = []
    sig = {"fingerprint": "f1", "title": "待确认", "text": "有高风险待办",
           "severity": "high", "actionable_next": "去确认"}

    first = ProactiveScheduler(
        persist_path=path, checks=[("src", lambda: [sig])],
        notifier=lambda text, target: sent.append(text) or True,
        heartbeat_seconds=60,
    )
    first.tick(datetime(2026, 12, 25, 10, 0))
    restarted = ProactiveScheduler(
        persist_path=path, checks=[("src", lambda: [sig])],
        notifier=lambda text, target: sent.append(text) or True,
        heartbeat_seconds=60,
    )
    assert restarted.tick(datetime(2026, 12, 25, 10, 1))["heartbeat"]["signals"][0]["status"] == "deduped"
    assert len(sent) == 1
    assert restarted.status()["fingerprints"] == 1


def test_finance_daily_brief_jobs_use_real_reconcile(tmp_path):
    rt = FinanceRuntime(
        policy_path=str(tmp_path / "policy.yaml"),
        data_path=str(tmp_path / "data.json"))
    rt.import_csv("examples/sample_transactions.csv")
    brief = DailyBriefStore(rt, persist_path=tmp_path / "decisions.jsonl")
    jobs, checks = proactive.build_finance_jobs(brief)
    assert len(jobs) == 1 and jobs[0].expr == "0 9 * * *"
    assert len(checks) == 1

    out = jobs[0].handler()
    assert out and out["severity"] == "high" and "异常消费" in out["text"]
    signals = checks[0][1]()
    assert signals and signals[0]["fingerprint"] == out["fingerprint"]
    # 新增一条高风险待办后巡检指纹随之变化
    from foxclaw.finance.daily_brief import _make_item
    item = _make_item("review_anomaly", "high", "异常消费", "测试", {"entity": "extra"},
                      {"action": "review_only"})
    brief._items[item["id"]] = item
    assert item["id"] in checks[0][1]()[0]["fingerprint"]


class _EchoAdapter:
    CHANNEL = "echo"
    running = True
    last_error = ""

    def __init__(self, on_message=None):
        self.on_message = on_message
        self.sent = []

    def normalize(self, raw):
        return None

    def send(self, msg):
        self.sent.append(msg)
        return SendResult(True, message_id="m1")

    def reply(self, inbound, text):
        return self.send(OutboundMessage(
            conversation_id=inbound.conversation_id, text=text))


class _Supervisor:
    async def run_task(self, text, context=None):
        return {"result": "ok"}


def test_channel_dispatcher_delivers_proactive_notices_and_confirmations(monkeypatch):
    from foxclaw.channels import InboundMessage
    from foxclaw.channels.confirm import ChannelConfirmHandler
    from foxclaw.channels.dispatcher import ChannelDispatcher

    monkeypatch.delenv("FOXCLAW_PROACTIVE_TARGET", raising=False)
    monkeypatch.setenv("FOXCLAW_CHANNEL_TRUSTED_SENDERS", "me")
    broker = ConfirmationBroker()
    original = {"legacy-nonce": {"action": "legacy", "args": {}}}
    handler = ChannelConfirmHandler(broker, lambda nonce: original.get(nonce))
    adapter = _EchoAdapter()
    disp = ChannelDispatcher(_Supervisor(), confirm_handler=handler)
    disp.register_channel(adapter)

    sched = ProactiveScheduler(
        broker=broker,
        checks=[("src", lambda: [{
            "fingerprint": "f1", "title": "待确认", "text": "有高风险待办",
            "severity": "high", "actionable_next": "去确认",
        }])],
        heartbeat_seconds=60,
    )
    assert disp.attach_proactive(sched) is True
    assert disp.attach_proactive(sched) is False  # 幂等

    # 没有用户会话时无法投递 → 记 log，不报错
    assert sched.tick(datetime(2026, 12, 25, 10, 0))["heartbeat"]["signals"][0]["status"] == "log"
    assert adapter.sent == []

    # 用户私信一次，主动消息回到该会话
    import asyncio
    asyncio.run(disp.handle(InboundMessage(
        channel="echo", message_id="m0", text="你好", sender_id="me",
        conversation_id="conv-1")))
    assert sched.tick(datetime(2026, 12, 25, 10, 1))["heartbeat"]["signals"][0]["status"] == "notify"
    assert adapter.sent[-1].conversation_id == "conv-1"
    assert adapter.sent[-1].text == "有高风险待办"

    # 渠道确认码查询同时覆盖主动待确认与原有待确认
    assert handler.pending_lookup("legacy-nonce") == original["legacy-nonce"]
    req = sched.request_outbound(datetime(2026, 12, 25, 10, 1), "send_message",
                                 {"to": "A"}, "给 A 发消息", "owner")
    nonce = req["confirm_nonce"]
    assert handler.pending_lookup(nonce)["action"] == "send_message"
    before = len(adapter.sent)
    asyncio.run(disp.handle(InboundMessage(
        channel="echo", message_id="m2", text=f"确认: {nonce}",
        sender_id="me", conversation_id="conv-1")))
    assert len(adapter.sent) >= before + 2  # 已批准的对外动作 + 确认回执
    assert "给 A 发消息" in [m.text for m in adapter.sent[before:]]

    # 显式目标覆盖
    monkeypatch.setenv("FOXCLAW_PROACTIVE_TARGET", "channel:echo:conv-override")
    sched2 = ProactiveScheduler(
        checks=[("src", lambda: [{
            "fingerprint": "f2", "title": "提醒", "text": "定时提醒",
            "severity": "high", "actionable_next": "查看",
        }])], heartbeat_seconds=60)
    disp.attach_proactive(sched2)
    assert sched2.tick(datetime(2026, 12, 25, 10, 2))["heartbeat"]["signals"][0]["status"] == "notify"
    assert adapter.sent[-1].conversation_id == "conv-override"


def test_register_channel_auto_attaches_active_scheduler(monkeypatch):
    from foxclaw.channels.dispatcher import ChannelDispatcher
    monkeypatch.delenv("FOXCLAW_PROACTIVE_TARGET", raising=False)
    sched = ProactiveScheduler(heartbeat_seconds=60)
    proactive.set_active(sched)
    try:
        disp = ChannelDispatcher(_Supervisor())
        disp.register_channel(_EchoAdapter())
        assert disp._proactive_scheduler is sched
    finally:
        proactive.set_active(None)
