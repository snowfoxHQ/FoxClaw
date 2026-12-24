"""财务每日简报与待办确认队列（确定性、审批与执行分离、幂等）。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from foxclaw.finance.daily_brief import DailyBriefStore
from foxclaw.finance.models import Transaction
from foxclaw.finance.runtime import FinanceRuntime


def _runtime(tmp_path: Path) -> FinanceRuntime:
    return FinanceRuntime(
        policy_path=str(tmp_path / "policy.yaml"),
        data_path=str(tmp_path / "data.json"))


def _txn(amount, entity, category="food", days_ago=1) -> Transaction:
    return Transaction(
        amount=amount, category=category, entity=entity, account="default",
        timestamp=(datetime.now() - timedelta(days=days_ago)).isoformat())


def test_brief_signals_and_review_idempotency(tmp_path):
    rt = _runtime(tmp_path)
    for i in range(5):
        rt.add_transaction(_txn(-40 - i, f"午饭{i}"), run_gatekeeper=False)
    rt.add_transaction(_txn(-4500, "异常大额"), run_gatekeeper=False)
    rt.set_budget("food", 200)
    path = tmp_path / "decisions.jsonl"
    store = DailyBriefStore(rt, persist_path=path)

    brief = store.build(date="2026-12-24")
    assert brief["date"] == "2026-12-24"
    assert brief["summary"]["transaction_count"] == 6
    assert brief["summary"]["pending"] > 0
    assert "2026-12-24" in brief["lines"][0]
    review = next(i for i in brief["items"] if i["status"] == "pending")
    assert review["proposal"]["action"] == "review_only"

    r1 = store.decide(review["id"], "approve")
    assert r1["ok"] is True and r1["effect"] == "marked_reviewed"
    assert store.decide(review["id"], "approve")["code"] == "already_decided"
    assert store.decide("no-such-item", "approve")["code"] == "unknown_item"
    assert store.decide(review["id"], "maybe")["code"] == "invalid_decision"

    brief2 = store.build(date="2026-12-25")
    assert brief2["summary"]["pending"] == brief["summary"]["pending"] - 1
    assert next(i for i in brief2["items"] if i["id"] == review["id"])["status"] == "approved"

    restarted = DailyBriefStore(rt, persist_path=path)
    assert restarted.decide(review["id"], "reject")["code"] == "already_decided"


def test_external_import_and_duplicate_tag_only_after_approval(tmp_path, monkeypatch):
    rt = _runtime(tmp_path)
    rt.add_transaction(_txn(-88, "已有商户"), run_gatekeeper=False)
    store = DailyBriefStore(rt)
    brief = store.build(external_records=[
        {"amount": -120, "entity": "外部新商户", "date": "2026-12-23", "ref": "ext-1"},
    ])
    imp = next(i for i in brief["items"] if i["kind"] == "import_external")
    dup = next(i for i in brief["items"] if i["kind"] == "flag_duplicate")
    assert len(rt.transactions) == 1
    assert "suspected_duplicate" not in rt.transactions[0].tags

    assert store.decide(imp["id"], "approve")["effect"] == "imported"
    assert len(rt.transactions) == 2
    assert rt.transactions[-1].source == "brief_import"
    assert store.decide(imp["id"], "approve")["code"] == "already_decided"
    assert len(rt.transactions) == 2

    assert store.decide(dup["id"], "reject")["effect"] == "rejected"
    assert "suspected_duplicate" not in rt.transactions[0].tags
    other = _make_dup_item(rt.transactions[0].id)
    store._items[other["id"]] = other
    assert store.decide(other["id"], "approve")["effect"] == "tagged"
    assert "suspected_duplicate" in rt.transactions[0].tags
    assert rt.transactions[0].amount == -88

    veto = SimplePolicyVerdict()
    monkeypatch.setattr(rt.policy, "evaluate_transaction", lambda *a, **k: [veto])
    blocked = store.build(external_records=[
        {"amount": -200, "entity": "被守门人拦截", "date": "2026-12-24", "ref": "ext-2"},
    ])
    b = next(i for i in blocked["items"] if i["kind"] == "import_external")
    assert store.decide(b["id"], "approve")["code"] == "blocked_by_gatekeeper"
    assert len(rt.transactions) == 2


class SimplePolicyVerdict:
    action = "veto"

    def to_dict(self):
        return {"action": "veto", "rule_id": "test_veto"}


def _make_dup_item(tid: str):
    from foxclaw.finance.daily_brief import _make_item
    return _make_item("flag_duplicate", "medium", "dup", "reason",
                      {"id": tid},
                      {"action": "tag_suspected_duplicate", "transaction_id": tid})
