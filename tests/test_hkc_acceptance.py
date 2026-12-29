"""HKC-04 回归验收：跨消费方状态语义、置信度分离、位置追溯与真值来源边界。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent.parent
for p in (str(ROOT), str(ROOT / "vendor" / "hkc")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest


def _claim(kid, status, conf, supports=None, domain="d"):
    from hkc_core.models.enums import ClaimStatus
    from hkc_core.models.ku import ClaimKU
    ku = ClaimKU(
        ku_id=kid, name=f"Apple {status}", summary=f"Apple {status}",
        statement=f"Apple {status}", domain=domain,
        claim_status=ClaimStatus(status), confidence=conf,
        supports=list(supports or []),
        source_text=f"Apple {status} source",
    )
    ku.extra["source_location"] = {
        "chunk_index": {"active": 0, "pending": 1, "disputed": 2,
                        "superseded": 3, "rejected": 4}.get(status, 0),
        "char_start": 0, "char_end": 10, "source": "apple.md",
        "section": "Apple",
    }
    return ku


@pytest.fixture
def container(tmp_path):
    from hkc_api.container import init_container, reset_container
    c = init_container(data_dir=str(tmp_path / "hkc"), embedding_kind="stub")
    try:
        from hkc_core.models.ku import EvidenceKU
        c.graph_store.put(EvidenceKU(
            ku_id="EVD_APPLE", name="Apple 来源", source="apple.md",
            summary="Apple source evidence"))
        for kid, status, conf in (
            ("C_ACT", "active", 0.8), ("C_PEN", "pending", 0.4),
            ("C_DIS", "disputed", 0.6), ("C_SUP", "superseded", 0.8),
            ("C_REJ", "rejected", 0.8),
        ):
            c.graph_store.put(_claim(kid, status, conf, ["EVD_APPLE"]))
        c.search.build_index()
        yield c
    finally:
        reset_container()


class _BM25Client:
    """统一用 bm25 避免 stub embedding 在 hybrid 下无结果。"""

    def __init__(self, c):
        from hkc_sdk import DirectClient
        self._inner = DirectClient(c)

    def search(self, query, mode="hybrid", top_k=10, domain="", **kwargs):
        return self._inner.search(
            query, mode="bm25", top_k=top_k, domain=domain, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_all_consumers_share_status_contract_and_traceability(container, monkeypatch):
    from foxclaw.search.hkc_read_port import HKCReadPort
    from foxclaw.agents.mixins.augment import AugmentMixin
    from foxclaw.core.task_semantics import build_task_contract, link_constraints_knowledge
    from foxclaw.mcp_server import build_foxclaw_mcp

    c = container
    client = _BM25Client(c)

    default_ids = {h.ku_id for h in client.search("Apple", top_k=20)}
    assert {"C_ACT", "C_PEN"} <= default_ids
    assert not {"C_DIS", "C_SUP", "C_REJ"} & default_ids
    disputed = {h.ku_id for h in client.search(
        "Apple", top_k=20, include_disputed=True)}
    assert "C_DIS" in disputed and "C_SUP" not in disputed
    history = {h.ku_id for h in client.search(
        "Apple", top_k=20, include_history=True)}
    assert {"C_SUP", "C_REJ"} <= history

    # HKCReadPort：状态保留，历史过滤，相关度与置信度分离，位置保留
    raws = {r.id: r for r in HKCReadPort(client=client).query("Apple", top_k=20)}
    assert {"C_ACT", "C_PEN"} <= set(raws)
    assert not {"C_DIS", "C_SUP", "C_REJ"} & set(raws)
    pen = raws["C_PEN"]
    assert pen.knowledge_status == "pending"
    assert pen.confidence == pytest.approx(0.4)
    assert pen.epistemic_confidence == pytest.approx(0.4)
    assert pen.relevance_score is not None
    assert pen.source_location.get("source") == "apple.md"
    assert pen.supports == ["EVD_APPLE"]

    # FoxClaw API 检索端点
    mod = __import__("foxclaw.api.routes.knowledge", fromlist=["knowledge_search"])
    svc = SimpleNamespace(
        available=True, client=client,
        embedding_info={"semantic": False, "backend": "stub", "degraded": False},
    )
    monkeypatch.setattr(mod, "_hkc_or_none", lambda: svc)
    resp = asyncio.run(mod.knowledge_search(mod.KnowledgeSearchPayload(
        query="Apple", mode="bm25", top_k=20)))
    api_hits = {h["ku_id"]: h for h in resp["hits"]}
    assert "C_PEN" in api_hits and "C_DIS" not in api_hits and "C_SUP" not in api_hits
    assert api_hits["C_PEN"]["claim_status"] == "pending"
    assert api_hits["C_PEN"]["epistemic_confidence"] == pytest.approx(0.4)
    assert api_hits["C_PEN"]["source_location"]["source"] == "apple.md"
    assert api_hits["C_PEN"]["evidence"][0]["ku_id"] == "EVD_APPLE"
    resp_dis = asyncio.run(mod.knowledge_search(mod.KnowledgeSearchPayload(
        query="Apple", mode="bm25", top_k=20, include_disputed=True)))
    assert "C_DIS" in {h["ku_id"] for h in resp_dis["hits"]}
    resp_hist = asyncio.run(mod.knowledge_search(mod.KnowledgeSearchPayload(
        query="Apple", mode="bm25", top_k=20, include_history=True)))
    assert {"C_SUP", "C_REJ"} <= {h["ku_id"] for h in resp_hist["hits"]}

    # MCP search / get 与服务端同语义
    os_obj = SimpleNamespace(hkc=SimpleNamespace(
        available=True, client=client,
        container=SimpleNamespace(graph_store=c.graph_store)))
    tools = build_foxclaw_mcp(lambda: os_obj)._tool_manager._tools
    mcp_hits = {h["id"]: h for h in tools["knowledge_search"].fn(
        query="Apple", top_k=20)}
    assert "C_PEN" in mcp_hits and "C_DIS" not in mcp_hits and "C_SUP" not in mcp_hits
    assert mcp_hits["C_PEN"]["claim_status"] == "pending"
    assert mcp_hits["C_PEN"]["epistemic_confidence"] == pytest.approx(0.4)
    assert mcp_hits["C_PEN"]["source_location"]["source"] == "apple.md"
    detail = tools["knowledge_get"].fn("C_PEN")
    assert detail["claim_status"] == "pending"
    assert detail["epistemic_confidence"] == pytest.approx(0.4)
    assert detail["source_location"]["source"] == "apple.md"
    assert detail["supports"] == ["EVD_APPLE"]
    assert detail["evidence"][0]["ku_id"] == "EVD_APPLE"

    # augment：候选必须带标记，历史不注入
    class _HKC:
        available = True

    hkc_handle = _HKC()
    hkc_handle.client = client

    class Dummy(AugmentMixin):
        ABILITY_AUGMENT = True

        def __init__(self):
            self._caps = {"hkc": hkc_handle}
            self._taint_level = 0

        def _think(self, *a, **k):
            return None

        def available_abilities(self):
            return [{"ability_key": "apple", "display_name": "Apple",
                     "domain": "d", "sufficient": True}]

    out = Dummy()._ability_augment("Apple", [{"role": "user", "content": "Apple"}])
    ctx = out[0]["content"]
    assert "[候选/未验证]" in ctx and "Apple pending" in ctx
    assert "Apple disputed" not in ctx and "Apple superseded" not in ctx

    # task_semantics：只读证据连接保留状态，历史不进入
    tc = build_task_contract({
        "task_id": "t1", "goal": "Apple task", "constraints": ["Apple"],
        "acceptance_criteria": [], "artifacts": [],
    })
    links = link_constraints_knowledge(tc, hkc_client=client, top_k=20)
    by_ref = {l["ref"]: l for l in links}
    assert "C_PEN" in by_ref and "C_SUP" not in by_ref and "C_REJ" not in by_ref
    assert by_ref["C_PEN"]["knowledge_status"] == "pending"
    assert by_ref["C_PEN"]["confidence"] == pytest.approx(0.4)


def test_evidence_fusion_does_not_use_relevance_as_confidence():
    from foxclaw.search.models import EvidenceGraph, EvidenceNode, SourceType
    from foxclaw.search.evidence import EvidenceFusion

    graph = EvidenceGraph()
    graph.add_node(EvidenceNode(
        id="a", fact="unknown confidence", source=SourceType.KNOWLEDGE,
        origin="hkc:a", confidence=None, relevance_score=0.99))
    graph.add_node(EvidenceNode(
        id="b", fact="known confidence", source=SourceType.KNOWLEDGE,
        origin="hkc:b", confidence=0.4, relevance_score=0.1))

    payload = graph.to_dict()["nodes"]
    a = next(n for n in payload if n["id"] == "a")
    assert a["confidence"] is None and a["epistemic_confidence"] is None
    assert a["relevance_score"] == pytest.approx(0.99)
    fused = EvidenceFusion().confidence(graph)
    assert fused == pytest.approx(0.4), "未知置信度不能按检索相关度抬高整体置信度"


def test_truth_pipeline_trace_alone_is_not_verification():
    from foxclaw.core.system_bus import SystemBus
    from foxclaw.core.truth_pipeline import TruthPipeline
    from foxclaw.knowledge import TruthCrystallizer

    class _FakeHKC:
        available = True

        def __init__(self):
            self.client = self
            self.calls = []

        def ingest_text(self, text, source_title="", domain="", metadata=None):
            self.calls.append((text, domain, metadata))
            return None

    hkc = _FakeHKC()
    tc = TruthCrystallizer(hkc_provider=lambda: hkc, enabled=True)
    bus = SystemBus()
    TruthPipeline(bus)
    bus.subscribe("truth.appended", tc.on_truth, exact=True)

    bus.publish("execution.completed", {
        "agent_id": "finance", "task": "报销检查",
        "result": "全部通过", "blocked": False,
    })
    tc.drain()
    bus.publish("execution.completed", {
        "agent_id": "finance", "task": "报销复核",
        "result": "全部通过", "blocked": False,
        "verification": {"passed": True, "status": "verified",
                         "evidence": [{"tool": "finance_check", "status": "verified"}]},
    })
    tc.drain()

    assert len(hkc.calls) == 2
    meta_unverified = hkc.calls[0][2]
    assert meta_unverified["provenance"]["source"] == "execution"
    assert meta_unverified["provenance"]["event"] == "execution.completed"
    assert meta_unverified["provenance"]["agent_id"] == "finance"
    assert meta_unverified["provenance"]["task"] == "报销检查"
    assert meta_unverified["provenance"]["trace"].get("recorded_at")
    assert meta_unverified["verification"]["verified"] is False
    assert meta_unverified["verification"]["status"] == "unverified"
    assert meta_unverified["verification"]["evidence"] == []
    meta_verified = hkc.calls[1][2]
    assert meta_verified["provenance"]["trace"].get("recorded_at")
    assert meta_verified["verification"]["verified"] is True
    assert meta_verified["verification"]["evidence"][0]["tool"] == "finance_check"


def test_unverified_execution_truth_stays_pending_end_to_end(tmp_path):
    from hkc_api.container import init_container, reset_container
    from hkc_sdk import DirectClient
    from hkc_kde.models import ExtractionResult, RawExtraction
    from foxclaw.core.system_bus import SystemBus
    from foxclaw.core.truth_pipeline import TruthPipeline
    from foxclaw.knowledge import TruthCrystallizer

    c = init_container(data_dir=str(tmp_path / "hkc"), embedding_kind="stub")
    try:
        class _Extractor:
            def extract(self, chunks, progress_cb=None):
                doc_id = chunks[0].doc_id if chunks else "doc"
                raw = RawExtraction(claims=[{
                    "statement": "unverified execution fact",
                    "confidence": 0.95,
                }])
                raw.chunk_id = chunks[0].chunk_id if chunks else ""
                raw.chunk_index = 0
                return ExtractionResult(doc_id=doc_id, source=doc_id, items=[raw])

        c.kde.extractor = _Extractor()
        svc = SimpleNamespace(available=True, client=DirectClient(c))
        tc = TruthCrystallizer(hkc_provider=lambda: svc, enabled=True)
        bus = SystemBus()
        TruthPipeline(bus)
        bus.subscribe("truth.appended", tc.on_truth, exact=True)
        bus.publish("execution.completed", {
            "agent_id": "finance", "task": "报销检查",
            "result": "执行完成", "blocked": False,
        })
        tc.drain()

        claims = [
            k for k in c.graph_store.query_all(limit=50)
            if getattr(getattr(k, "ku_type", None), "value", "") == "Claim"
            and getattr(getattr(k, "claim_status", None), "value", "") == "pending"
        ]
        assert claims, "未验证执行真值应进入候选知识"
        claim = next(k for k in claims if "unverified execution fact" in (k.statement or ""))
        assert claim.claim_status.value == "pending"
        assert claim.extra.get("provenance", {}).get("agent_id") == "finance"
        assert claim.extra.get("verification", {}).get("verified") is False
        evds = [
            k for k in c.graph_store.query_all(limit=50)
            if getattr(getattr(k, "ku_type", None), "value", "") == "Evidence"
        ]
        assert any(getattr(e, "name", "") == "真值" for e in evds), "应保留真值来源 Evidence"
    finally:
        c.close()
        reset_container()
