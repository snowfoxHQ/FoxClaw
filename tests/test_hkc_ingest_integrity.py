"""HKC-03 摄入完整性回归：位置追溯、部分成功、chunk 续跑、缺失段补齐与重复语义。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent.parent
for p in (str(ROOT), str(ROOT / "vendor" / "hkc")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest


def _write_three_chunk_md(tmp_path: Path) -> Path:
    path = tmp_path / "guide.md"
    path.write_text(
        "# 手册\n\n"
        "## Alpha\n\nAlpha fact zero.\n\n"
        "## Beta\n\nBeta fact one.\n\n"
        "## Gamma\n\nGamma fact two.\n",
        encoding="utf-8",
    )
    return path


def _container(tmp_path, monkeypatch):
    from hkc_api.container import init_container, reset_container
    monkeypatch.setenv("HKC_EMBEDDING", "stub")
    monkeypatch.setenv("HKC_MAX_CHUNKS_PER_DOC", "0")
    c = init_container(data_dir=str(tmp_path / "hkc"), embedding_kind="stub")
    return c, reset_container


class _ChunkExtractor:
    """按 chunk 产出 Claim，支持指定 chunk_index 失败，并记录每次收到的 chunk。"""

    def __init__(self, fail_indices=()):
        self.fail_indices = set(fail_indices)
        self.seen: list[list[int]] = []

    def extract(self, chunks, progress_cb=None):
        from hkc_kde.models import ExtractionResult, RawExtraction
        self.seen.append([getattr(c, "chunk_index", -1) for c in chunks])
        items = []
        failed = []
        for c in chunks:
            idx = getattr(c, "chunk_index", -1)
            if idx in self.fail_indices:
                failed.append(c.chunk_id)
                continue
            words = ["Alpha", "Beta", "Gamma"]
            word = words[idx % len(words)] if idx >= 0 else "Fact"
            raw = RawExtraction(
                claims=[{
                    "statement": f"{word} fact {idx}",
                    "confidence": 0.5,
                    "domain": "test",
                }],
                source_hint=c.source_hint,
            )
            if hasattr(raw, "chunk_id"):
                raw.chunk_id = c.chunk_id
                raw.chunk_index = idx
            items.append(raw)
        if progress_cb is not None:
            progress_cb(len(chunks), max(1, len(chunks)))
        return ExtractionResult(
            doc_id=chunks[0].doc_id if chunks else "",
            source="",
            items=items,
            failed_chunk_ids=failed,
        )


def test_chunk_positions_and_search_expose_source_location(tmp_path, monkeypatch):
    c, reset = _container(tmp_path, monkeypatch)
    try:
        md = _write_three_chunk_md(tmp_path)
        c.kde.extractor = _ChunkExtractor()
        out = c.kde.ingest_file_detailed(
            str(md), source="manual.md", source_title="手册")

        assert out.status == "complete"
        assert out.total_chunks == 3 and out.completed_chunks == 3
        claims = [ku for ku in out.kus if getattr(getattr(ku, "ku_type", None), "value", "") == "Claim"]
        assert len(claims) == 3
        locs = []
        for ku in claims:
            loc = ku.extra.get("source_location") or {}
            locs.append(loc)
            assert loc.get("chunk_index") in (0, 1, 2)
            assert loc.get("char_end", 0) > loc.get("char_start", 0)
            assert loc.get("source") == "manual.md"
            assert loc.get("doc_id") == out.doc_id
            assert loc.get("section") in ("Alpha", "Beta", "Gamma")
        assert {loc["chunk_index"] for loc in locs} == {0, 1, 2}

        evds = [ku for ku in out.kus if getattr(getattr(ku, "ku_type", None), "value", "") == "Evidence"]
        assert len(evds) == 1
        assert evds[0].extra.get("content_hash") == out.content_hash
        assert evds[0].extra.get("doc_id") == out.doc_id

        c.search.build_index()
        hits = c.search.search("Alpha", mode="bm25", top_k=10)
        alpha = next(h for h in hits if "fact" in (h.summary or ""))
        assert alpha.source_location.get("chunk_index") in (0, 1, 2)
        assert alpha.source_location.get("source") == "manual.md"
    finally:
        c.close()
        reset()


def test_partial_cap_report_resume_and_duplicate_semantics(tmp_path, monkeypatch):
    from hkc_core.models.enums import KUType
    from hkc_kde.kde import DuplicateDocumentError

    c, reset = _container(tmp_path, monkeypatch)
    try:
        md = _write_three_chunk_md(tmp_path)
        data = md.read_bytes()
        monkeypatch.setenv("HKC_MAX_CHUNKS_PER_DOC", "1")
        fake = _ChunkExtractor()
        c.kde.extractor = fake

        out1 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out1.status == "partial"
        assert out1.total_chunks == 3 and out1.completed_chunks == 1
        assert len(out1.skipped_chunks) == 2 and out1.failed_chunks == []
        assert fake.seen == [[0]]
        assert c.kde.is_duplicate_content(data) is False

        out2 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out2.status == "partial"
        assert out2.completed_chunks == 2 and len(out2.skipped_chunks) == 1
        assert fake.seen[-1] == [1]
        assert c.kde.is_duplicate_content(data) is False

        out3 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out3.status == "complete"
        assert out3.completed_chunks == 3
        assert out3.skipped_chunks == [] and out3.failed_chunks == []
        assert fake.seen[-1] == [2]
        assert c.kde.is_duplicate_content(data) is True

        evds = c.graph_store.query_by_type(KUType.EVIDENCE, status="active", limit=100)
        assert len(evds) == 1, "续跑应复用同一文档 Evidence"
        rec = c.graph_store.get_ingest_record(out3.content_hash)
        assert rec is not None and rec["status"] == "complete"
        assert len(rec["completed_chunks"]) == 3
        assert all(v["status"] == "done" for v in rec["chunk_map"].values())

        with pytest.raises(DuplicateDocumentError):
            c.kde.ingest_file_detailed(str(md), source="manual.md")
    finally:
        c.close()
        reset()


def test_failed_chunk_retry_only_extracts_missing_chunk(tmp_path, monkeypatch):
    c, reset = _container(tmp_path, monkeypatch)
    try:
        md = _write_three_chunk_md(tmp_path)
        monkeypatch.setenv("HKC_MAX_CHUNKS_PER_DOC", "0")
        first = _ChunkExtractor(fail_indices=[1])
        c.kde.extractor = first

        out1 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out1.status == "partial"
        assert out1.completed_chunks == 2
        assert len(out1.failed_chunks) == 1
        assert first.seen == [[0, 1, 2]]
        rec1 = c.graph_store.get_ingest_record(out1.content_hash)
        assert rec1["status"] == "partial" and len(rec1["failed_chunks"]) == 1

        second = _ChunkExtractor()
        c.kde.extractor = second
        out2 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out2.status == "complete"
        assert out2.completed_chunks == 3
        assert second.seen == [[1]], "重试只应抽取上次失败的 chunk"
        rec2 = c.graph_store.get_ingest_record(out2.content_hash)
        assert rec2["status"] == "complete"
        assert rec2["failed_chunks"] == []
        assert all(v["status"] == "done" for v in rec2["chunk_map"].values())
    finally:
        c.close()
        reset()


def test_all_failed_document_can_retry_from_failed_state(tmp_path, monkeypatch):
    c, reset = _container(tmp_path, monkeypatch)
    try:
        md = _write_three_chunk_md(tmp_path)
        monkeypatch.setenv("HKC_MAX_CHUNKS_PER_DOC", "0")
        c.kde.extractor = _ChunkExtractor(fail_indices=[0, 1, 2])
        out1 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out1.status == "failed"
        assert out1.completed_chunks == 0 and len(out1.failed_chunks) == 3
        assert out1.kus == []
        assert c.kde.is_duplicate_content(md.read_bytes()) is False

        retry = _ChunkExtractor()
        c.kde.extractor = retry
        out2 = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out2.status == "complete" and out2.completed_chunks == 3
        assert retry.seen == [[0, 1, 2]]
    finally:
        c.close()
        reset()


def test_interrupted_extraction_reuses_persisted_chunk_results(tmp_path, monkeypatch):
    from hkc_kde.models import RawExtraction

    c, reset = _container(tmp_path, monkeypatch)
    try:
        md = _write_three_chunk_md(tmp_path)
        monkeypatch.setenv("HKC_MAX_CHUNKS_PER_DOC", "0")

        class _InterruptingExtractor:
            def __init__(self):
                self.seen = []

            def extract(self, chunks, progress_cb=None, on_chunk=None):
                self.seen.append([c.chunk_index for c in chunks])
                first = chunks[0]
                raw = RawExtraction(
                    claims=[{"statement": f"Alpha fact {first.chunk_index}",
                             "confidence": 0.5, "domain": "test"}],
                    source_hint=first.source_hint,
                    chunk_id=first.chunk_id,
                    chunk_index=first.chunk_index,
                )
                if on_chunk is not None:
                    on_chunk(first, raw)
                raise KeyboardInterrupt("simulated mid-ingest interruption")

        c.kde.extractor = _InterruptingExtractor()
        with pytest.raises(KeyboardInterrupt):
            c.kde.ingest_file_detailed(str(md), source="manual.md")

        rec = c.graph_store.get_ingest_record(
            __import__("hashlib").sha256(md.read_bytes()).hexdigest())
        assert rec is not None and rec["status"] == "in_progress"
        assert len(rec["chunk_results"]) == 1, "中断前完成的 chunk 抽取结果应已落盘"

        retry = _ChunkExtractor()
        c.kde.extractor = retry
        out = c.kde.ingest_file_detailed(str(md), source="manual.md")
        assert out.status == "complete" and out.completed_chunks == 3
        assert retry.seen == [[1, 2]], "已缓存的 chunk 0 不应重新抽取"
        claims = [ku for ku in out.kus
                  if getattr(getattr(ku, "ku_type", None), "value", "") == "Claim"]
        assert len(claims) == 3
    finally:
        c.close()
        reset()


def test_chunker_keeps_chunk_index_char_offsets_and_pages():
    from hkc_kde.chunker import Chunker
    from hkc_kde.models import Chapter, ParsedDocument, Section

    doc = ParsedDocument(
        doc_id="DOC_POS", title="t", source="s", doc_type="PDF",
        chapters=[Chapter("CH_1", "Ch1", [
            Section("S1", "甲" * 2000, page=2),
            Section("S2", "乙" * 2000, page=3),
        ])],
    )
    chunks = Chunker().chunk(doc)
    assert len(chunks) > 1
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert chunks[0].char_start == 0 and chunks[0].char_end > 0
    assert all(c.page_start == 2 and c.page_end == 3 for c in chunks)


def test_ingest_response_exposes_partial_status():
    from hkc_api.routes.knowledge import _ingest_response
    from hkc_kde.kde import IngestOutcome

    ku = SimpleNamespace(ku_id="CLM_1", ku_type=SimpleNamespace(value="Claim"))
    resp = _ingest_response([ku], IngestOutcome(
        status="partial", content_hash="abc", doc_id="DOC_1",
        total_chunks=3, completed_chunks=1,
        failed_chunks=["f1"], skipped_chunks=["s1", "s2"], error="partial",
    ))
    assert resp.status == "partial"
    assert resp.chunks_total == 3 and resp.chunks_completed == 1
    assert resp.chunks_failed == 1 and resp.chunks_skipped == 2
    assert resp.content_hash == "abc"


def test_async_job_exposes_partial_status():
    from hkc_api.ingest_jobs import IngestJobRegistry
    from hkc_kde.kde import IngestOutcome

    reg = IngestJobRegistry(max_workers=1)
    try:
        job = reg.create("partial.md")
        reg._run(job, lambda progress: IngestOutcome(
            kus=[], status="partial", content_hash="abc",
            total_chunks=3, completed_chunks=1,
            failed_chunks=["f1"], skipped_chunks=["s1"],
        ))
        snap = reg.get(job.job_id)
        assert snap["status"] == "done"
        assert snap["ingest_status"] == "partial"
        assert snap["chunks_completed"] == 1
        assert snap["chunks_failed"] == 1 and snap["chunks_skipped"] == 1
    finally:
        reg.shutdown()
