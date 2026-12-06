"""A7: 批量操作两阶段锁定 + 用户确认闭环。

plan_id 只锁定"这批操作是什么",不证明用户批准;执行必须另持一次性确认 nonce。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from foxclaw.core.batch_plan import BatchPlanBroker, op_fingerprint
from foxclaw.core.confirm_nonce import ConfirmationBroker
from foxclaw.skills.desktop import desktop_act


class _Gate:
    def __init__(self, deny=(), confirm=()):
        self.deny = set(deny)
        self.confirm = set(confirm)

    def check_action(self, spec, args, rules=None, confirmed=False):
        assert confirmed is False, "批量逐条授权不得被整批确认概括放行"
        if spec.id in self.deny:
            return SimpleNamespace(level="deny", reason=f"denied: {spec.id}",
                                   decision_id="d-deny")
        if spec.id in self.confirm:
            return SimpleNamespace(level="confirm", reason=f"confirm: {spec.id}",
                                   decision_id="d-confirm")
        return SimpleNamespace(level="allow", reason="", decision_id="d-ok")


class _Rules:
    pass


def _act_log():
    calls = []

    async def act(action, args):
        calls.append((action, args))
        return {"ok": True, "action": action, "args": args}
    return act, calls


def _prepare(act, ops, *, b=None, confirms=None, session="s1", gate=None):
    b = BatchPlanBroker() if b is None else b
    confirms = ConfirmationBroker() if confirms is None else confirms
    prep = asyncio.run(desktop_act(
        gate or _Gate(), act, "plan:prepare",
        {"plan_action": "ui:batch", "ops": ops},
        rules=_Rules(), plans=b, confirms=confirms, session=session))
    return b, confirms, prep


def _execute(gate, act, b, confirms, prep, ops, *, confirmed=True,
             nonce=None, session="s1", plan_action="ui:batch"):
    return asyncio.run(desktop_act(
        gate, act, "plan:execute",
        {"plan_action": plan_action, "plan_id": prep["plan_id"], "ops": ops},
        rules=_Rules(), plans=b, confirms=confirms, session=session,
        confirmed=confirmed,
        confirm_nonce=prep["confirm_nonce"] if nonce is None else nonce))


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
    ok2, _ = b.consume("s1", r["plan_id"], "ui:batch", ops)
    assert not ok2


@pytest.mark.parametrize("mutator", [
    lambda ops: [{**ops[0], "value": "tampered"}],
    lambda ops: ops + [{"action": "invoke", "locator": {}}],
    lambda ops: [{"action": "set_value", "locator": {}}],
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


def test_prepare_signs_confirmation_bound_to_execute():
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 3}}]
    _, confirms, prep = _prepare(act, ops)
    assert prep["denied"] and prep["level"] == "confirm"
    assert prep["confirm_nonce"] and prep["confirm_expires_at"] > 0
    assert prep["execution_backend"] == "blocked"
    # 工具层据此把确认项登记为 execute,而不是回注 prepare 的 nonce
    assert prep["pending_action"] == "plan:execute"
    assert prep["pending_args"] == {
        "plan_action": "ui:batch", "plan_id": prep["plan_id"], "ops": ops}
    assert len(confirms.pending("s1")) == 1
    assert calls == []

    # 登记的 execute 参数确实能通过确认校验
    pending = confirms.pending("s1")[0]
    assert pending["action"] == "plan:execute"
    assert confirms.consume("s1", prep["confirm_nonce"],
                            action="plan:execute", args=prep["pending_args"])[0]


def test_prepare_fails_closed_without_confirms():
    act, calls = _act_log()
    r = asyncio.run(desktop_act(_Gate(), act, "plan:prepare",
                   {"plan_action": "ui:batch", "ops": [{"action": "invoke"}]},
                   rules=_Rules(), plans=BatchPlanBroker(),
                   confirms=None, session="s1"))
    assert not r["ok"] and r["denied"] and "确认服务" in r["error"]
    assert calls == []


def test_execute_without_confirmation_is_denied():
    """P0-01 回归:prepare 后只带 plan_id 直接 execute 必须拒绝。"""
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 1}}]
    b, confirms, prep = _prepare(act, ops)
    exe = _execute(_Gate(), act, b, confirms, prep, ops, confirmed=False)
    assert not exe["ok"] and exe["denied"] and exe["level"] == "confirm"
    assert calls == []
    # 两道门禁都未被消费:随后带正确 nonce 仍能执行
    assert _execute(_Gate(), act, b, confirms, prep, ops)["ok"]
    assert len(calls) == 1


def test_execute_with_confirmed_true_but_no_nonce_is_denied():
    act, calls = _act_log()
    ops = [{"action": "invoke"}]
    b, confirms, prep = _prepare(act, ops)
    exe = _execute(_Gate(), act, b, confirms, prep, ops, nonce="")
    assert not exe["ok"] and exe["nonce_reject"] == "missing_nonce"
    assert calls == []


def test_prepare_then_execute_happy_path():
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 1}},
           {"action": "invoke", "locator": {"index": 2}}]
    b, confirms, prep = _prepare(act, ops)
    exe = _execute(_Gate(), act, b, confirms, prep, ops)
    assert exe["ok"] and len(exe["results"]) == 2 and len(calls) == 2
    assert not confirms.pending("s1"), "确认码一次性作废"


def test_execute_rejects_replayed_nonce():
    act, calls = _act_log()
    ops = [{"action": "invoke"}]
    b, confirms, prep = _prepare(act, ops)
    assert _execute(_Gate(), act, b, confirms, prep, ops)["ok"]
    replay = _execute(_Gate(), act, b, confirms, prep, ops)
    assert not replay["ok"]
    assert replay["nonce_reject"] in ("already_used", "unknown_nonce")
    assert len(calls) == 1


def test_execute_rejects_tampered_ops():
    """改 ops 后 nonce 指纹失配,任何一条都不能执行。"""
    act, calls = _act_log()
    ops = [{"action": "invoke", "locator": {"index": 1}}]
    tampered = [{"action": "invoke", "locator": {"index": 99}}]
    b, confirms, prep = _prepare(act, ops)
    exe = _execute(_Gate(), act, b, confirms, prep, tampered)
    assert not exe["ok"] and exe["nonce_reject"] == "args_mismatch"
    assert calls == []


def test_execute_rejects_expired_nonce():
    clock = {"t": 1000.0}
    act, calls = _act_log()
    ops = [{"action": "invoke"}]
    b = BatchPlanBroker()
    confirms = ConfirmationBroker(clock=lambda: clock["t"])
    _, _, prep = _prepare(act, ops, b=b, confirms=confirms)
    clock["t"] += 400.0
    exe = _execute(_Gate(), act, b, confirms, prep, ops)
    assert not exe["ok"] and exe["nonce_reject"] == "expired"
    assert calls == []


def test_execute_still_respects_policy_deny():
    """整批确认不等于绕过默认拒绝:shell/删除仍被 policy_gate 拦。"""
    b = BatchPlanBroker()
    confirms = ConfirmationBroker()
    act, calls = _act_log()
    ops = [{"command": "rm -rf /"}]
    prep = asyncio.run(desktop_act(_Gate(), act, "plan:prepare",
                   {"plan_action": "shell:run", "ops": ops},
                   rules=_Rules(), plans=b, confirms=confirms, session="s1"))
    gate = _Gate(deny={"desktop:shell:run"})
    exe = asyncio.run(desktop_act(gate, act, "plan:execute",
                   {"plan_action": "shell:run", "plan_id": prep["plan_id"], "ops": ops},
                   rules=_Rules(), plans=b, confirms=confirms, session="s1",
                   confirmed=True, confirm_nonce=prep["confirm_nonce"]))
    assert not exe["ok"] and exe["results"][0]["denied"]
    assert calls == []


def test_execute_still_respects_policy_confirm():
    """整批用户确认不概括放行逐条 ask:策略层 confirm 独立拦下。"""
    act, calls = _act_log()
    ops = [{"path": "a.txt", "content": "hi"}]
    b, confirms, prep = _prepare(act, ops)
    gate = _Gate(confirm={"desktop:ui:batch"})
    exe = _execute(gate, act, b, confirms, prep, ops)
    assert not exe["ok"] and exe["results"][0]["level"] == "confirm"
    assert calls == []


def test_plan_requires_broker():
    act, _ = _act_log()
    r = asyncio.run(desktop_act(_Gate(), act, "plan:prepare",
                   {"plan_action": "ui:batch", "ops": [{"action": "invoke"}]},
                   rules=_Rules(), plans=None,
                   confirms=ConfirmationBroker(), session="s1"))
    assert not r["ok"] and r["denied"]
