"""HKC-01 知识可信度回归：状态语义、证据字段、置信度分离、Truth Crystallizer 来源标记。"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).parent.parent
for p in (str(ROOT), str(ROOT / "vendor" / "hkc")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest


def _claim(kid, status, conf, supports=None, name=None, statement=None):
    from hkc_core.models.enums import ClaimStatus
    from hkc_core.models.ku import ClaimKU
    return ClaimKU(
        ku_id=kid,
        name=name or kid,
        summary=statement or kid,
        statement=statement or kid,
        domain="d",
        claim_status=ClaimStatus(status),
        confidence=conf,
        supports=list(supports or []),
    )


def _evidence(eid, name="book"):
    from hkc_core.models.ku import EvidenceKU
    return EvidenceKU(ku_id=eid, name=name, source=name, summary="source text")


@pytest.fixture
def container(tmp_path):
    from hkc_api.container import init_container, reset_container
    c = init_container(data_dir=str(tmp_path / "hkc"), embedding_kind="stub")
    try:
        yield c
    finally:
        reset_container()


def test_search_status_semantics_and_evidence_fields(container):
    c = container
    c.graph_store.put(_evidence("EVD_1"))
    c.graph_store.put(_claim("C_ACT", "active", 0.8, ["EVD_1"], statement="Apple is red"))
    c.graph_store.put(_claim("C_PEN", "pending", 0.4, ["EVD_1"], statement="Apple is red pending"))
    c.graph_store.put(_claim("C_DIS", "disputed", 0.6, ["EVD_1"], statement="Apple is disputed"))
    c.graph_store.put(_claim("C_SUP", "superseded", 0.8, ["EVD_1"], statement="Apple was old"))
    c.graph_store.put(_claim("C_REJ", "rejected", 0.8, ["EVD_1"], statement="Apple was rejected"))
    c.search.build_index()

    default = c.search.search("Apple", mode="bm25", top_k=20)
    ids = {r.ku_id for r in default}
    assert {"C_ACT", "C_PEN"} <= ids
    assert not {"C_DIS", "C_SUP", "C_REJ"} & ids

    active = next(r for r in default if r.ku_id == "C_ACT")
    assert active.claim_status == "active"
    assert active.epistemic_confidence == pytest.approx(0.8)
    assert active.score != active.epistemic_confidence
    assert active.supports == ["EVD_1"]
    assert active.source_text == ""
    assert active.evidence and active.evidence[0]["ku_id"] == "EVD_1"
    pending = next(r for r in default if r.ku_id == "C_PEN")
    assert pending.claim_status == "pending"
    assert pending.epistemic_confidence == pytest.approx(0.4)
    non_claim = next((r for r in default if r.ku_id == "EVD_1"), None)
    if non_claim is not None:
        assert non_claim.epistemic_confidence is None

    disputed = {r.ku_id for r in c.search.search("Apple", mode="bm25", top_k=20, include_disputed=True)}
    assert "C_DIS" in disputed
    history = {r.ku_id for r in c.search.search("Apple", mode="bm25", top_k=20, include_history=True)}
    assert {"C_SUP", "C_REJ"} <= history

    from hkc_sdk import DirectClient
    hits = DirectClient(c).search("Apple", mode="bm25", top_k=20)
    hit = next(h for h in hits if h.ku_id == "C_ACT")
    assert hit.claim_status == "active"
    assert hit.epistemic_confidence == pytest.approx(0.8)
    assert hit.supports == ["EVD_1"]
    assert hit.evidence[0]["ku_id"] == "EVD_1"

    from hkc_core.models.enums import ClaimStatus
    c.graph_store.patch_ku("C_ACT", extra={"claim_status": ClaimStatus.SUPERSEDED.value})
    c._do_sync_ku("C_ACT")
    after_default = {r.ku_id for r in c.search.search("Apple", mode="bm25", top_k=20)}
    assert "C_ACT" not in after_default
    after_history = {r.ku_id for r in c.search.search(
        "Apple", mode="bm25", top_k=20, include_history=True)}
    assert "C_ACT" in after_history


def test_kee_history_claims_excluded_and_pending_boundaries(container):
    c = container
    c.graph_store.put(_evidence("EVD_1"))
    c.graph_store.put(_evidence("EVD_2"))
    c.kee.embedder.score = lambda a, b: -0.9

    # 只有历史（SUPERSEDED）Claim 时，新 PENDING Claim 不得与其冲突或建卡
    c.graph_store.put(_claim("OLD", "superseded", 0.9, ["EVD_1"], name="old_claim",
                             statement="old fact"))
    new1 = _claim("NEW1", "pending", 0.5, ["EVD_2"], name="new_claim",
                  statement="opposite fact")
    c.graph_store.put(new1)
    c.kee._process_new_claim(new1)
    assert c.graph_store.list_conflicts(status="open") == []
    assert c.graph_store.get("NEW1").claim_status.value == "pending"

    # 同向匹配：未验证 PENDING 证据不得并入 ACTIVE，也不改变其置信度
    c.kee.embedder.score = lambda a, b: 0.9
    c.graph_store.put(_claim("ACT", "active", 0.8, ["EVD_1"], name="active_claim",
                             statement="alpha is true"))
    new2 = _claim("NEW2", "pending", 0.5, ["EVD_2"], name="new_claim2",
                  statement="alpha is true too")
    c.graph_store.put(new2)
    c.kee._process_new_claim(new2)
    act = c.graph_store.get("ACT")
    assert act.supports == ["EVD_1"]
    assert act.confidence == pytest.approx(0.8)
    assert c.graph_store.get("NEW2").claim_status.value == "pending"

    # PENDING 与 ACTIVE 冲突：允许建冲突卡，但不自动裁决/升级
    c.kee.embedder.score = lambda a, b: -0.9
    c.graph_store.put(_claim("ACT2", "active", 0.95, ["EVD_1"], name="act2",
                             statement="beta is on"))
    new3 = _claim("NEW3", "pending", 0.5, ["EVD_2"], name="new3",
                  statement="beta is off")
    c.graph_store.put(new3)
    c.kee._process_new_claim(new3)
    assert c.graph_store.get("ACT2").claim_status.value == "active"
    assert c.graph_store.get("NEW3").claim_status.value == "pending"
    cards = c.graph_store.list_conflicts(status="open")
    assert any({card.claim_a_id, card.claim_b_id} == {"ACT2", "NEW3"} for card in cards)


def test_dedup_keeps_retired_history_and_blocks_pending_into_active(container):
    c = container
    c.graph_store.put(_evidence("EVD_1"))
    c.graph_store.put(_evidence("EVD_2"))
    act = _claim("ACT", "active", 0.8, ["EVD_1"], name="same claim",
                 statement="same statement")
    c.graph_store.put(act)
    dup = _claim("DUP", "pending", 0.5, ["EVD_2"], name="same claim",
                 statement="same statement")
    c.graph_store.put(dup)
    c.kee.dedup.rebuild_index()
    hit = c.kee.dedup.check_and_merge(dup)
    assert hit is None
    assert c.graph_store.get("DUP") is not None
    assert c.graph_store.get("DUP").claim_status.value == "pending"
    act_after = c.graph_store.get("ACT")
    assert act_after.supports == ["EVD_1"]
    assert act_after.confidence == pytest.approx(0.8)

    retired = _claim("RET", "superseded", 0.8, ["EVD_1"], name="retired claim",
                     statement="retired statement")
    c.graph_store.put(retired)
    c.kee.dedup.rebuild_index()
    fresh = _claim("FRESH", "pending", 0.5, ["EVD_2"], name="retired claim",
                   statement="retired statement")
    c.graph_store.put(fresh)
    assert c.kee.dedup.check_and_merge(fresh) is None, "历史 Claim 不应作为去重合并目标"


def test_hkc_read_port_and_task_semantics_separate_confidence_and_status():
    from foxclaw.search.hkc_read_port import HKCReadPort
    from foxclaw.core.task_semantics import build_task_contract, link_entities_knowledge

    class _Client:
        def search(self, query, mode="hybrid", top_k=10, domain=""):
            return [
                types.SimpleNamespace(
                    ku_id="K1", name="budget rule", summary="budget needs approval",
                    score=0.99, mode=mode, ku_type="Claim", claim_status="pending",
                    epistemic_confidence=None, source_text="budget needs approval",
                    sources=["EVD_1"], supports=["EVD_1"], contradicts=[],
                    conflict_refs=[], evidence=[{"ku_id": "EVD_1"}]),
                types.SimpleNamespace(
                    ku_id="K2", name="old budget rule", summary="old rule",
                    score=0.90, mode=mode, ku_type="Claim", claim_status="superseded",
                    epistemic_confidence=0.8, source_text="old rule",
                    sources=[], supports=[], contradicts=[], conflict_refs=[],
                    evidence=[]),
            ]

    hits = HKCReadPort(client=_Client()).query("budget", top_k=5)
    assert len(hits) == 1
    assert hits[0].knowledge_status == "pending"
    assert hits[0].confidence is None
    assert hits[0].epistemic_confidence is None
    assert hits[0].relevance_score == pytest.approx(0.99)
    assert hits[0].supports == ["EVD_1"]

    tc = build_task_contract(types.SimpleNamespace(
        task_id="t1", goal="整理预算", constraints=["预算不超过 500 元"],
        acceptance_criteria=[], artifacts=[]), entities=["预算"])
    links = link_entities_knowledge(tc, hkc_client=_Client(), top_k=2)
    budget_links = [l for l in links if l.get("subject_id") == "budget"]
    assert budget_links
    assert budget_links[0]["knowledge_status"] == "pending"
    assert budget_links[0]["confidence"] is None


def test_augment_labels_pending_and_disputed_and_skips_history():
    from foxclaw.agents.mixins.augment import AugmentMixin
    hits = [
        types.SimpleNamespace(ku_id="K1", name="预算规则", summary="需审批",
                              claim_status="pending"),
        types.SimpleNamespace(ku_id="K2", name="预算争议", summary="存在分歧",
                              claim_status="disputed"),
        types.SimpleNamespace(ku_id="K3", name="预算旧规则", summary="已废弃",
                              claim_status="superseded"),
        types.SimpleNamespace(ku_id="K4", name="预算当前规则", summary="当前有效",
                              claim_status="active"),
        types.SimpleNamespace(ku_id="K5", name="预算未知规则", summary="状态缺失",
                              ku_type="Claim", claim_status=""),
    ]

    class _HKC:
        available = True

        class client:
            @staticmethod
            def search(*a, **k):
                return hits

    class Dummy(AugmentMixin):
        ABILITY_AUGMENT = True

        def __init__(self):
            self._caps = {"hkc": _HKC()}
            self._taint_level = 0

        def _think(self, *a, **k):
            return None

        def available_abilities(self):
            return [{"ability_key": "k", "display_name": "预算",
                     "domain": "finance", "sufficient": True}]

    messages = [{"role": "user", "content": "帮我处理预算"}]
    out = Dummy()._ability_augment("预算", messages)
    ctx = out[0]["content"]
    assert "[候选/未验证]" in ctx
    assert "[有争议]" in ctx
    assert "[状态未知]" in ctx
    assert "预算旧规则" not in ctx
    assert "预算当前规则" in ctx


def test_truth_crystallizer_provenance_and_unverified_stays_pending(container):
    from foxclaw.knowledge import TruthCrystallizer

    class _HKC:
        available = True
        def __init__(self):
            self.client = self
            self.calls = []
        def ingest_text(self, text, source_title="", domain="", metadata=None):
            self.calls.append((text, domain, metadata))
            return None

    hkc = _HKC()
    tc = TruthCrystallizer(hkc_provider=lambda: hkc, enabled=True)
    tc.on_truth(types.SimpleNamespace(payload={
        "truth": {"fact": "执行结果一"}, "agent_id": "finance",
        "task": "报销检查", "trace": {"recorded_at": "t0"},
    }))
    tc.on_truth(types.SimpleNamespace(payload={
        "truth": {"fact": "执行结果二"}, "agent_id": "finance",
        "task": "报销检查", "verification": {"passed": True, "status": "pass"},
    }))
    tc.drain()
    assert len(hkc.calls) == 2
    meta_unverified = hkc.calls[0][2]
    assert meta_unverified["provenance"]["agent_id"] == "finance"
    assert meta_unverified["provenance"]["task"] == "报销检查"
    assert meta_unverified["verification"]["verified"] is False
    meta_verified = hkc.calls[1][2]
    assert meta_verified["verification"]["verified"] is True
    failed_meta = TruthCrystallizer._build_metadata({
        "verification": {"passed": False, "status": "verified"}})
    assert failed_meta["verification"]["verified"] is False

    # KDE 写入 metadata；未验证的高置信 Claim 即使 KEE 处理也必须保持 PENDING
    from hkc_kde.models import ExtractionResult, RawExtraction
    from hkc_sdk import DirectClient

    class _Extractor:
        def extract(self, chunks, progress_cb=None):
            doc_id = chunks[0].doc_id if chunks else "doc"
            raw = RawExtraction(claims=[{
                "statement": "unverified execution fact",
                "confidence": 0.95,
            }])
            return ExtractionResult(doc_id=doc_id, source=doc_id, items=[raw])

    container.kde.extractor = _Extractor()
    res = DirectClient(container).ingest_text(
        "执行结果", source_title="真值", domain="finance",
        metadata=meta_unverified)
    assert res.ku_ids
    claim = next(ku for ku in
                 (container.graph_store.get(i) for i in res.ku_ids)
                 if getattr(getattr(ku, "ku_type", None), "value", "") == "Claim")
    assert claim.extra.get("provenance", {}).get("agent_id") == "finance"
    assert claim.extra.get("verification", {}).get("verified") is False
    assert container.graph_store.get(claim.ku_id).claim_status.value == "pending"
