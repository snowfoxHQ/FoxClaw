"""前沿 Agent 共同架构增量:共享黑板 / 态势压缩 / 正确性元指标。"""
import pytest

from foxclaw.core.metrics import MetricsCollector
from foxclaw.core.shared_blackboard import SharedBlackboard
from foxclaw.core.shared_write import SharedWriteDenied, SharedWritePolicy
from foxclaw.core.task_context import TaskContext
from foxclaw.orchestration import GlobalSituation


def test_task_context_shared_blackboard_is_bounded_and_serializable():
    tc = TaskContext.create("t1", "goal")
    for i in range(60):
        tc.publish_blackboard(f"k{i}", {"n": i}, "supervisor")

    assert len(tc.shared_blackboard) == 50
    assert tc.read_blackboard("k59")[0]["value"]["n"] == 59
    assert isinstance(tc.to_dict()["shared_blackboard"], list)


def test_shared_blackboard_goes_through_write_guard():
    class Backend:
        pass

    backend = Backend()
    backend.shared_write_policy = SharedWritePolicy(mode="enforce")
    backend.shared_write_spine = None

    tc = TaskContext.create("t2", "goal")
    SharedBlackboard(backend, tc, "supervisor").publish("ok", "v")
    assert tc.read_blackboard("ok")

    with pytest.raises(SharedWriteDenied):
        SharedBlackboard(backend, tc, "finance").publish("no", "v")
    assert not tc.read_blackboard("no")


def test_global_situation_to_compact_is_bounded():
    sit = GlobalSituation(
        finance={"note": "x" * 300, "count": 2},
        alerts=[{"severity": "warn", "message": "m", "extra": "x"} for _ in range(20)],
    )
    compact = sit.to_compact()

    assert set(compact) == {"domains", "alerts", "timestamp"}
    assert len(compact["alerts"]) == 10
    assert len(compact["domains"]["finance"]["note"]) == 160
    assert "extra" not in compact["alerts"][0]


def test_metrics_records_agent_correctness():
    m = MetricsCollector()
    m.record_agent_correctness("finance", 1.0, 0.5)
    m.record_agent_correctness("finance", 0.0, 0.7)

    snap = m.snapshot()["agents"]["finance"]
    assert snap["count"] == 2
    assert snap["block_rate"] == 0.5
    assert snap["avg_confidence"] == 0.6
    assert 'foxclaw_agent_block_rate{agent="finance"} 0.5' in m.prometheus_text()


def test_situation_endpoint_supports_compact():
    from fastapi.testclient import TestClient

    from foxclaw.api import app

    with TestClient(app) as c:
        full = c.get("/api/orchestration/situation")
        assert full.status_code == 200, full.text
        assert "finance" in full.json()

        compact = c.get("/api/orchestration/situation", params={"compact": "true"})
        assert compact.status_code == 200, compact.text
        assert set(compact.json()) == {"domains", "alerts", "timestamp"}
