"""前沿 Agent CUA/渠道增量:渠道确认回复 / TaskContext 状态数据结构。"""
import asyncio

from foxclaw.channels import ChannelAdapter, InboundMessage, SendResult
from foxclaw.channels.confirm import ChannelConfirmHandler
from foxclaw.channels.dispatcher import ChannelDispatcher
from foxclaw.core.confirm_nonce import ConfirmationBroker
from foxclaw.core.finish_gate import FAIL, events_from_report
from foxclaw.core.task_context import STATUS_IN_PROGRESS, TaskContext


class MockAdapter(ChannelAdapter):
    CHANNEL = "mock"

    def __init__(self):
        super().__init__()
        self.sent = []

    def normalize(self, raw):
        return None

    def send(self, msg):
        self.sent.append(msg.text)
        return SendResult(True)


class MockSupervisor:
    def __init__(self):
        self.calls = []

    async def run_task(self, text, context=None):
        self.calls.append(text)
        return {"result": "normal"}


def test_channel_confirm_reply_is_opt_in_and_binds_candidate(monkeypatch):
    monkeypatch.setenv("FOXCLAW_CHANNEL_TRUSTED_SENDERS", "u1")
    broker = ConfirmationBroker(clock=lambda: 1000.0)
    issued = broker.issue("mock:c:u1", "desktop_act", {"action": "click", "x": 1})
    nonce = issued["nonce"]
    pending = {nonce: {"action": "desktop_act", "args": {"action": "click", "x": 1}}}

    supervisor = MockSupervisor()
    disp = ChannelDispatcher(
        supervisor,
        confirm_handler=ChannelConfirmHandler(broker, lambda n: pending.get(n)))
    adapter = MockAdapter()
    disp.register_channel(adapter)

    result = asyncio.run(disp.handle(InboundMessage(
        channel="mock", message_id="m1", text=f"确认 {nonce}",
        sender_id="u1", conversation_id="c")))
    assert result["confirmed"] is True
    assert "已确认" in adapter.sent[-1]
    assert supervisor.calls == []

    bad = asyncio.run(disp.handle(InboundMessage(
        channel="mock", message_id="m2", text="确认 bad",
        sender_id="u1", conversation_id="c")))
    assert bad["confirmed"] is False
    assert supervisor.calls == []

    plain = ChannelDispatcher(supervisor)
    plain.register_channel(MockAdapter())
    asyncio.run(plain.handle(InboundMessage(
        channel="mock", message_id="m3", text="普通问题",
        sender_id="u1", conversation_id="c")))
    assert supervisor.calls == ["普通问题"]


def test_gate_events_and_candidate_terminal_are_audit_only():
    tc = TaskContext.create("t", "goal")
    tc.set_candidate_terminal("SUCCESS")
    assert tc.candidate_terminal == "SUCCESS"
    assert tc.status == STATUS_IN_PROGRESS

    events = events_from_report({"status": FAIL, "at": 1.0,
                                 "failures": [{"check": "file_artifact",
                                               "ref": "x", "reason": "missing"}]})
    assert len(events) == 1 and events[0]["status"] == FAIL
    tc.add_gate_event(**events[0])
    assert tc.gate_events == events
    assert tc.status == STATUS_IN_PROGRESS
    assert tc.to_dict()["candidate_terminal"] == "SUCCESS"
