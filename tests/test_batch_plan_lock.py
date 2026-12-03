"""A7: 批量操作两阶段锁定——锁定路径集/操作集，计划外拒绝。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from foxclaw.core.batch_plan import BatchPlanBroker, op_fingerprint
from foxclaw.skills.desktop import desktop_act


class _Gate:
    def __init__(self, deny=()):
        self.deny = set(deny)

    def check_action(self, spec, args, rules=None, confirmed=False):
        if spec.id in self.deny:
            return SimpleNamespace(level="deny", reason=f"denied: {spec.id}",
                                   decision_id="d-deny")
        return SimpleNamespace(level="allow", reason="", decision_id="d-ok")


class _Rules:
    pass


def _act_log():
    calls = []

    async def act(action, args):
        calls.append((action, args))
        return {"ok": True, "action": action, "args": args}
    return act, calls


def test_op_fingerprint_is_order_independent():
    assert op_fingerprint({"a": 1, "b": 2}) == op_fingerprint({"b": 2, "a": 1})
    assert op_fingerprint({"a": 1}) != op_fingerprint({"a": 2})


def test_broker_issue_and_consume():
    b = BatchPlanBroker()
    ops = [{"action": "invoke", "locator": {"index": 3}}]
    r = b.issue("s1", "ui:batch", ops)
    assert r["ok"] and r["op_count"] == 1
    ok, why = b.consume("s1", r["plan_id"], "ui:batch", ops)
    assert ok, why
    # 一次性
    ok2, _ = b.consume("s1", r["plan_id"], "ui:batch", ops)
    assert not ok2


@pytest.mark.parametrize("mutator", [
    lambda ops: [{**ops[0], "value": "tampered"}],       # 改参数
    lambda ops: ops + [{"action": "invoke", "locator": {}}],  # 新增操作
    lambda ops: [{"action": "set_value", "locator": {}}],     # 改动作
])
def test_broker_rejects_out_of_plan(mutator):
    b = BatchPlanBroker()
    ops = [{"action": "invoke", "locator": {"index": 3}}]
    pid = b.issue("s1", "ui:batch", ops)["plan_id"]
    ok, why = b.consume("s1", pid, "ui:batch", mutator(ops))
    assert not ok and "锁定集" in why


def test_broker_rejects_session_and_action_mismatch():
    b = BatchPlanBroker()
    ops = [{"action": "invoke"}]
    pid = b.issue("s1", "ui:batch", ops)["plan_id"]
    assert not b.consume("s2", pid, "ui:batch", ops)[0]
    assert not b.consume("s1", pid, "file:write", ops)[0]


def test_prepare_then_execute_happy_path():
    b = BatchPlanBroker()
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 1}},
           {"action": "invoke", "locator": {"index": 2}}]

    prep = asyncio.run(desktop_act(_Gate(), act, "plan:prepare",
                    {"plan_action": "ui:batch", "ops": ops},
                    rules=_Rules(), plans=b, session="s1"))
    assert prep["level"] == "confirm" and prep["plan_id"]

    exe = asyncio.run(desktop_act(_Gate(), act, "plan:execute",
                   {"plan_action": "ui:batch", "plan_id": prep["plan_id"], "ops": ops},
                   rules=_Rules(), plans=b, session="s1"))
    assert exe["ok"] and len(exe["results"]) == 2 and len(calls) == 2


def test_execute_rejects_tampered_ops():
    b = BatchPlanBroker()
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 1}}]
    pid = b.issue("s1", "ui:batch", ops)["plan_id"]

    exe = asyncio.run(desktop_act(_Gate(), act, "plan:execute",
                   {"plan_action": "ui:batch", "plan_id": pid,
                    "ops": [{"action": "invoke", "locator": {"index": 99}}]},
                   rules=_Rules(), plans=b, session="s1"))
    assert not exe["ok"] and exe["level"] == "blocked" and "锁定集" in exe["plan_reject"]
    assert calls == [], "计划外操作一条都不能执行"


def test_execute_still_respects_policy_deny():
    """计划批准不等于绕过默认拒绝:shell/删除仍被 policy_gate 拦。"""
    b = BatchPlanBroker()
    act, calls = _act_log()
    ops = [{"command": "rm -rf /"}]
    pid = b.issue("s1", "shell:run", ops)["plan_id"]
    gate = _Gate(deny={"desktop:shell:run"})

    exe = asyncio.run(desktop_act(gate, act, "plan:execute",
                   {"plan_action": "shell:run", "plan_id": pid, "ops": ops},
                   rules=_Rules(), plans=b, session="s1"))
    assert not exe["ok"] and exe["results"][0]["denied"]
    assert calls == [], "被 policy 拒绝的动作不能执行"


def test_plan_requires_broker():
    act, _ = _act_log()
    r = asyncio.run(desktop_act(_Gate(), act, "plan:prepare",
                       {"plan_action": "ui:batch", "ops": [{"action": "invoke"}]},
                       rules=_Rules(), plans=None))
    assert not r["ok"] and r["denied"]
