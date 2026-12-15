"""前沿 Agent 领域增量:行为信号 / 可证伪归因 / 行程重规划 / 协商契约 / 模态枚举。"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "hkc"))

from foxclaw.finance import FinanceRuntime
from foxclaw.itinerary import ItineraryRuntime
from foxclaw.learning import ReviewState, SpacedRepetition
from foxclaw.orchestration import CrossAgentRequest, Orchestrator


def test_behavior_signals_do_not_change_sm2_result():
    plain = ReviewState(item_id="a")
    signaled = ReviewState(item_id="a", signals={"query_count": 3, "hint_used": True})
    plain.due_date = signaled.due_date = "2026-01-01T00:00:00"
    sr = SpacedRepetition()
    sr.review(plain, 4)
    sr.review(signaled, 4)

    for field in ("interval", "ease_factor", "repetitions", "lapses"):
        assert getattr(signaled, field) == getattr(plain, field)
    assert signaled.due_date[:10] == plain.due_date[:10]
    assert signaled.signals["query_count"] == 3


def test_finance_attribution_is_falsifiable_and_opt_in():
    fr = FinanceRuntime(
        policy_path=str(Path(tempfile.mkdtemp()) / "frontier_policy.yaml"))
    fr.import_csv(str(ROOT / "examples" / "sample_transactions.csv"))
    fr.set_budget("food", 400)

    plain = fr.trace_category("food")
    attributed = fr.trace_category("food", with_attribution=True)
    assert "attribution" not in plain
    assert attributed["attribution"]["falsifier"]
    assert "without_primary_spent" in attributed["attribution"]["counterfactual"]

    rec = fr.reconcile([{"amount": -999, "entity": "ghost",
                         "date": "2026-01-01", "ref": "x1"}])
    assert any(a["kind"] == "unmatched_external" for a in rec["attributions"])


def test_itinerary_replan_keeps_visited_points():
    rt = ItineraryRuntime()
    first = rt.add_waypoint("A", lng=116.0, lat=39.0)
    rt.add_waypoint("B", lng=116.1, lat=39.1)
    rt.mark_visited(first["id"], "2026-01-01T09:00:00")

    result = rt.replan()
    assert result["visited_count"] == 1
    assert result["waypoint_count"] == 1
    assert first["id"] not in result["remaining_waypoint_ids"]
    assert next(w for w in rt.waypoints if w.id == first["id"]).actual_arrival


def test_negotiated_contract_is_read_only_derivation():
    req = CrossAgentRequest(from_agent="office", to_agent="finance",
                            request_type="budget_request", payload={"amount": 100},
                            status="approved", verdict="ok",
                            negotiation=[{"round": 1, "status": "approved",
                                          "verdict": "ok", "payload": {"amount": 100}}])
    contract = Orchestrator(caps={}).contract_of(req)
    assert contract is not None
    assert contract.rounds == 1
    assert contract.agreed_payload == {"amount": 100}
    assert contract.to_dict()["final_verdict"] == "ok"

    req.status = "rejected"
    assert Orchestrator(caps={}).contract_of(req) is None


def test_hkc_modality_enum_and_document_field():
    from hkc_core.models.enums import Modality
    from hkc_kde.models import ParsedDocument

    assert {m.value for m in Modality} == {"TEXT", "IMAGE", "AUDIO", "VIDEO"}
    doc = ParsedDocument(doc_id="d", title="t", source="s", doc_type="TXT")
    assert doc.modality == "TEXT"
