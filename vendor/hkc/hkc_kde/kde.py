"""
hkc-kde / kde.py
Knowledge Digest Engine 主引擎。

完整 Pipeline：
文件 / URL
  → Stage 1: Loader（解析原始格式）
  → Stage 2: Chunker（分块）+ Extractor（LLM 提取）
  → Stage 3: RelationshipDiscovery（关系发现）
  → Stage 4: Packager（写入 GraphStore，发布事件）
"""
# TODO: Replace with proper package install before v1 release

import hashlib
import inspect
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from hkc_core.graph.base import GraphStore
from hkc_core.utils.id_gen import IDGenerator
from hkc_kep.event_bus import EventBus

from .models import ParsedDocument, RawExtraction, ExtractionResult
from .chunker import Chunker, MAX_CHARS, OVERLAP_CHARS

# 单文档最多处理的 chunk 数(防止误传超大文件导致数小时的 LLM 调用与不可控账单)。
#
# 为什么是 800:按实际步长(MAX_CHARS - OVERLAP_CHARS = 1568 字符/段)折算,
# 800 段约覆盖 125 万字符,足以吞下一本普通电子书/一份长文档;按 batch=4、
# 并发 8 的实测口径约 1.3 小时、几元成本,属于"能跑完、看得见进度、账单可控"的
# 折中。而上传上限 20MB(约 700 万字符 ≈ 4400 段 ≈ 7 小时)远超这个量级,
# 若把上限调到 0(不限制),一次误传就会在后台连续跑大半天并持续产生费用,
# 中途既看不到头也无法回退,因此默认不给"全量跑完"的权限。
#
# 可经环境变量 HKC_MAX_CHUNKS_PER_DOC 覆盖:设 0 或负数 = 不限制(完整摄入整本书)。
# 真需要整本摄入时再显式放开,并自行承担耗时与费用。
# 注意:超出上限只处理前 N 段,而整文件内容哈希已入库,同一文件重传会被去重拦截,
# 想补齐剩余部分必须先把文件拆分成多份再分别上传。
DEFAULT_MAX_CHUNKS_PER_DOC = 800


class DuplicateDocumentError(Exception):
    """同一内容已完整摄入（内容 SHA-256 命中），拒绝重复摄入。"""
    pass


@dataclass
class IngestOutcome:
    """单次摄入的结果与可恢复状态，供 API/调用方区分完整/部分/失败/跳过。"""
    kus:               list = field(default_factory=list)
    status:            str  = "complete"   # complete | partial | failed | skipped
    content_hash:      str  = ""
    doc_id:            str  = ""
    source:            str  = ""
    source_title:      str  = ""
    total_chunks:      int  = 0
    completed_chunks:  int  = 0
    failed_chunks:     list = field(default_factory=list)
    skipped_chunks:    list = field(default_factory=list)
    error:             str  = ""


def content_hash_of(data: bytes) -> str:
    """计算内容 SHA-256 指纹，作为文档精确去重身份。"""
    return hashlib.sha256(data).hexdigest()


def _max_chunks_per_doc() -> int:
    """运行时读取单文档 chunk 上限(可经 HKC_MAX_CHUNKS_PER_DOC 覆盖)。<=0 表示不限制。"""
    raw = os.environ.get("HKC_MAX_CHUNKS_PER_DOC", "").strip()
    if not raw:
        return DEFAULT_MAX_CHUNKS_PER_DOC
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_MAX_CHUNKS_PER_DOC
from .extractor import Extractor
from .packager import KUPackager
from .loaders.text_loader import MarkdownLoader, TxtLoader
from .loaders.web_loader import WebLoader

logger = logging.getLogger(__name__)


class KnowledgeDigestEngine:

    def __init__(
        self,
        graph_store: GraphStore,
        event_bus:   EventBus,
        id_gen:      IDGenerator,
        api_key:     Optional[str] = None,
        model:       Optional[str] = None,
        provider:    str           = "anthropic",
        base_url:    Optional[str] = None,
    ):
        self.store     = graph_store
        self.bus       = event_bus
        self.id_gen    = id_gen
        self.chunker   = Chunker()
        self.extractor = Extractor(api_key=api_key, model=model, provider=provider, base_url=base_url)
        self.packager  = KUPackager(graph_store, event_bus, id_gen)
        self._ingest_memory: dict[str, dict] = {}

    # ── 文档摄入状态存取（默认随 GraphStore 持久化，非 SQLite 回落内存）──

    def _load_ingest_record(self, content_hash: str) -> Optional[dict]:
        if not content_hash:
            return None
        try:
            rec = self.store.get_ingest_record(content_hash)
        except Exception:
            rec = None
        if rec:
            return rec
        return self._ingest_memory.get(content_hash)

    def _save_ingest_record(self, content_hash: str, record: dict) -> None:
        if not content_hash:
            return
        self._ingest_memory[content_hash] = dict(record)
        try:
            self.store.save_ingest_record(content_hash, record)
        except Exception as e:
            logger.warning("保存摄入状态失败(%s): %s", content_hash[:12], e)

    @staticmethod
    def _chunk_key(chunk) -> str:
        idx = getattr(chunk, "chunk_index", -1)
        return hashlib.sha1(f"{idx}:{chunk.content}".encode("utf-8", "ignore")).hexdigest()[:16]

    def _chunk_descriptor(self, chunk, status: str) -> dict:
        return {
            "chunk_index": getattr(chunk, "chunk_index", -1),
            "chunk_id": getattr(chunk, "chunk_id", ""),
            "char_start": getattr(chunk, "char_start", 0),
            "char_end": getattr(chunk, "char_end", 0),
            "page_start": getattr(chunk, "page_start", 0),
            "page_end": getattr(chunk, "page_end", 0),
            "source_hint": getattr(chunk, "source_hint", ""),
            "status": status,
        }

    # ── 公开接口 ─────────────────────────────────────────────

    def ingest_file(
        self,
        path:         str,
        source_title: str = "",
        source_year:  int = 0,
        domain:       str = "",
        source:       str = "",
        collection:   str = "",
        progress_cb=None,
    ) -> list:
        """摄入本地文件并返回写入的 KU 列表（兼容旧调用方）。"""
        return self.ingest_file_detailed(
            path, source_title=source_title, source_year=source_year,
            domain=domain, source=source, collection=collection,
            progress_cb=progress_cb,
        ).kus

    def ingest_file_detailed(
        self,
        path:         str,
        source_title: str = "",
        source_year:  int = 0,
        domain:       str = "",
        source:       str = "",
        collection:   str = "",
        progress_cb=None,
    ) -> IngestOutcome:
        """摄入文件并返回带状态的 IngestOutcome；部分/失败文件可重传续跑补齐。"""
        path   = Path(path)
        suffix = path.suffix.lower()

        content_hash = content_hash_of(path.read_bytes())
        state = self._load_ingest_record(content_hash)
        if state and state.get("status") == "complete":
            raise DuplicateDocumentError(
                f"文件内容已摄入过（指纹 {content_hash[:12]}），请勿重复上传"
            )
        if state is None and self.find_evidence_by_content_hash(content_hash):
            raise DuplicateDocumentError(
                f"文件内容已摄入过（指纹 {content_hash[:12]}），请勿重复上传"
            )

        if suffix == ".pdf":
            doc = self._load_pdf(str(path))
        elif suffix in (".md", ".markdown"):
            doc = MarkdownLoader().load(str(path))
        elif suffix == ".txt":
            doc = TxtLoader().load(str(path))
        elif suffix in (".epub", ".mobi", ".azw3", ".azw"):
            from .loaders.ebook_loader import EbookLoader
            doc = EbookLoader().load(str(path))
        elif suffix == ".docx":
            from .loaders.office_loader import DocxLoader
            doc = DocxLoader().load(str(path))
        elif suffix == ".xlsx":
            from .loaders.office_loader import XlsxLoader
            doc = XlsxLoader().load(str(path))
        else:
            raise ValueError(
                f"不支持的文件格式: {suffix}，"
                "支持: .pdf .md .txt .epub .mobi .azw3 .docx .xlsx")

        if state:
            source = state.get("source") or source
            source_title = state.get("source_title") or source_title
        if source:
            doc.source = source   # 用调用方提供的来源标识覆盖临时盘路径

        return self._run_file_pipeline(
            doc,
            source_title = source_title or path.stem,
            source_year  = source_year,
            domain       = domain,
            collection   = collection,
            content_hash = content_hash,
            progress_cb  = progress_cb,
            state        = state,
        )

    def ingest_url(
        self,
        url:          str,
        source_title: str = "",
        source_year:  int = 0,
        domain:       str = "",
    ) -> list:
        """摄入网页 URL。"""
        doc = WebLoader().load(url)
        return self._run_pipeline(
            doc,
            source_title = source_title or url,
            source_year  = source_year,
            domain       = domain,
        )

    def ingest_text(
        self,
        text:         str,
        source:       str = "inline",
        source_title: str = "",
        source_year:  int = 0,
        domain:       str = "",
        metadata:     dict | None = None,
    ) -> list:
        """
        直接摄入文本字符串。
        适用于：已有文本内容、测试、管道传入。
        metadata: 可选来源/验证元数据（provenance / verification），写入 KU extra。
        """
        doc = MarkdownLoader().load_string(text, source=source)
        return self._run_pipeline(
            doc,
            source_title = source_title or source,
            source_year  = source_year,
            domain       = domain,
            ingest_meta  = metadata,
        )

    # ── 内部流程 ─────────────────────────────────────────────

    def _run_file_pipeline(
        self,
        doc,
        source_title: str,
        source_year:  int,
        domain:       str,
        collection:   str,
        content_hash: str,
        progress_cb=None,
        state:        dict | None = None,
    ) -> IngestOutcome:
        """文件摄入主管线：按 chunk 记录进度，支持失败/截断续跑与缺失段补齐。"""
        chunks = self.chunker.chunk(doc)
        total = len(chunks)
        if not chunks:
            return self._empty_document_outcome(doc, source_title, content_hash)
        prev = state or {}
        all_pairs = [(c, self._chunk_key(c)) for c in chunks]
        plan = self._plan_file_chunks(prev, all_pairs)
        if not plan["selected"]:
            return self._no_selected_outcome(
                doc, source_title, content_hash, total, all_pairs, prev, plan)
        result, extract_error = self._run_extraction_stage(
            doc, source_title, content_hash, total, prev, plan, all_pairs, progress_cb)
        extraction, succeeded_keys, failed_keys = self._build_extraction_result(
            doc, plan, result, extract_error)
        try:
            new_kus = self._package_file_result(
                extraction, doc, source_title, source_year, collection,
                content_hash, domain)
        except Exception as e:
            self._save_package_failure(
                doc, source_title, content_hash, total, prev, plan,
                all_pairs, failed_keys, e)
            raise
        return self._finalize_file_ingest(
            doc, source_title, content_hash, total, all_pairs, prev, plan,
            succeeded_keys, failed_keys, new_kus)

    def _empty_document_outcome(self, doc, source_title: str,
                                content_hash: str) -> IngestOutcome:
        record = {
            "content_hash": content_hash, "source": doc.source,
            "source_title": source_title, "doc_id": doc.doc_id,
            "status": "skipped", "total_chunks": 0,
            "completed_chunks": [], "failed_chunks": [],
            "skipped_chunks": [], "chunk_map": {}, "chunk_results": {},
            "ku_ids": [], "error": "文档无有效内容",
        }
        self._save_ingest_record(content_hash, record)
        return IngestOutcome(
            kus=[], status="skipped", content_hash=content_hash,
            doc_id=doc.doc_id, source=doc.source, source_title=source_title,
            total_chunks=0, completed_chunks=0, error="文档无有效内容")

    def _plan_file_chunks(self, prev: dict, all_pairs: list) -> dict:
        all_keys = [k for _, k in all_pairs]
        key_set = set(all_keys)
        done = {k for k in (prev.get("completed_chunks") or []) if k in key_set}
        prev_cache = prev.get("chunk_results") or {}
        all_cache = ({
            k: v for k, v in prev_cache.items()
            if k in key_set and k not in done and isinstance(v, dict)
        } if isinstance(prev_cache, dict) else {})
        outstanding = [(c, k) for c, k in all_pairs if k not in done]
        cap = _max_chunks_per_doc()
        if cap > 0 and len(outstanding) > cap:
            selected = outstanding[:cap]
            not_selected = outstanding[cap:]
            logger.warning(
                "文档过大:仍有 %d 个 chunk 待处理,本次按上限处理前 %d 个;"
                "其余 %d 个标记为 skipped,可再次上传同一文件续跑补齐",
                len(outstanding), len(selected), len(not_selected),
            )
        else:
            selected = outstanding
            not_selected = []
        return {
            "done": done,
            "prev_ku_ids": list(prev.get("ku_ids") or []),
            "all_cache": all_cache,
            "outstanding": outstanding,
            "selected": selected,
            "not_selected": not_selected,
            "selected_keys": {k for _, k in selected},
            "skipped_keys": [k for _, k in not_selected],
        }

    def _no_selected_outcome(self, doc, source_title: str, content_hash: str,
                             total: int, all_pairs: list, prev: dict,
                             plan: dict) -> IngestOutcome:
        done = plan["done"]
        outstanding = plan["outstanding"]
        status = "complete" if not outstanding else "partial"
        chunk_map = self._chunk_map_state(all_pairs, done, set(plan["all_cache"]))
        record = self._merge_ingest_record(prev, {
            "content_hash": content_hash, "source": doc.source,
            "source_title": source_title, "doc_id": doc.doc_id,
            "status": status, "total_chunks": total,
            "completed_chunks": sorted(done), "failed_chunks": [],
            "skipped_chunks": [k for _, k in outstanding],
            "chunk_map": chunk_map, "chunk_results": dict(plan["all_cache"]),
            "ku_ids": plan["prev_ku_ids"], "error": "",
        })
        self._save_ingest_record(content_hash, record)
        return IngestOutcome(
            kus=[], status=status, content_hash=content_hash,
            doc_id=doc.doc_id, source=doc.source, source_title=source_title,
            total_chunks=total, completed_chunks=len(done),
            skipped_chunks=[k for _, k in outstanding])

    def _chunk_map_state(self, all_pairs: list, done: set,
                         cache_keys: set | None = None,
                         failed_set: set | None = None,
                         skipped_set: set | None = None) -> dict:
        cache_keys = cache_keys or set()
        failed_set = failed_set or set()
        skipped_set = skipped_set or set()
        out = {}
        for c, k in all_pairs:
            if k in done:
                st = "done"
            elif k in cache_keys:
                st = "extracted"
            elif k in failed_set:
                st = "failed"
            elif k in skipped_set:
                st = "skipped"
            else:
                st = "pending"
            out[k] = self._chunk_descriptor(c, st)
        return out

    def _run_extraction_stage(self, doc, source_title: str, content_hash: str,
                              total: int, prev: dict, plan: dict,
                              all_pairs: list, progress_cb=None):
        selected = plan["selected"]
        done = plan["done"]
        all_cache = plan["all_cache"]
        selected_keys = plan["selected_keys"]
        to_extract = [(c, k) for c, k in selected if k not in all_cache]
        key_by_chunk_id = {c.chunk_id: k for c, k in selected}
        skipped_keys = [k for _, k in plan["not_selected"]]
        record_live = self._merge_ingest_record(prev, {
            "content_hash": content_hash, "source": doc.source,
            "source_title": source_title, "doc_id": doc.doc_id,
            "status": "in_progress", "total_chunks": total,
            "completed_chunks": sorted(done), "failed_chunks": [],
            "skipped_chunks": skipped_keys,
            "chunk_map": self._chunk_map_state(
                all_pairs, done, set(all_cache), set(), set(skipped_keys)),
            "chunk_results": dict(all_cache),
            "ku_ids": plan["prev_ku_ids"], "error": "",
        })
        self._save_ingest_record(content_hash, record_live)
        cache_lock = threading.Lock()

        def _on_chunk(chunk, raw):
            if raw is None:
                return
            key = key_by_chunk_id.get(getattr(chunk, "chunk_id", ""))
            if not key:
                return
            with cache_lock:
                all_cache[key] = raw.to_cache_dict()
                record_live["chunk_results"] = dict(all_cache)
                record_live["chunk_map"] = self._chunk_map_state(
                    all_pairs, done, set(all_cache), set(), set(skipped_keys))
                self._save_ingest_record(content_hash, dict(record_live))

        def _progress(processed, _total_sel):
            if progress_cb is not None:
                try:
                    base = len(done) + len(selected) - len(to_extract)
                    progress_cb(min(total, base + processed), total)
                except Exception:
                    pass

        result = None
        extract_error = None
        if to_extract:
            try:
                progress = _progress if (progress_cb is not None or all_cache) else None
                result = self._call_extractor(
                    [c for c, _ in to_extract], progress, _on_chunk)
            except Exception as e:
                extract_error = e
                if not any(k in all_cache for k in selected_keys):
                    failed_top = selected_keys - set(all_cache)
                    record = self._merge_ingest_record(prev, {
                        "content_hash": content_hash, "source": doc.source,
                        "source_title": source_title, "doc_id": doc.doc_id,
                        "status": "partial" if done else "failed",
                        "total_chunks": total, "completed_chunks": sorted(done),
                        "failed_chunks": sorted(failed_top),
                        "skipped_chunks": skipped_keys,
                        "chunk_map": self._chunk_map_state(
                            all_pairs, done, set(all_cache), failed_top,
                            set(skipped_keys)),
                        "chunk_results": dict(all_cache),
                        "ku_ids": plan["prev_ku_ids"], "error": str(e)[:500],
                    })
                    self._save_ingest_record(content_hash, record)
                    raise
        elif progress_cb is not None and all_cache:
            try:
                progress_cb(min(total, len(done) + len(selected_keys)), total)
            except Exception:
                pass
        return result, extract_error

    def _call_extractor(self, chunks, progress, on_chunk):
        fn = self.extractor.extract
        kwargs = {}
        if progress is not None:
            kwargs["progress_cb"] = progress
        if on_chunk is not None:
            try:
                params = inspect.signature(fn).parameters
                if "on_chunk" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    kwargs["on_chunk"] = on_chunk
            except (TypeError, ValueError):
                pass
        return fn(chunks, **kwargs)

    def _build_extraction_result(self, doc, plan: dict, result, extract_error):
        selected = plan["selected"]
        selected_keys = plan["selected_keys"]
        all_cache = plan["all_cache"]
        new_raws = list(getattr(result, "items", []) or []) if result is not None else []
        failed_raw_ids = (list(getattr(result, "failed_chunk_ids", []) or [])
                          if result is not None else [])
        by_chunk_id = {c.chunk_id: (c, k) for c, k in selected}
        raw_to_chunk, raw_for_key = self._seed_cached_raws(selected, all_cache)
        legacy_all_success = self._map_new_raws(
            new_raws, failed_raw_ids, selected, by_chunk_id,
            raw_for_key, raw_to_chunk, all_cache)
        has_raw_ids = bool(new_raws) and all(
            getattr(r, "chunk_id", "") for r in new_raws)
        if legacy_all_success:
            succeeded_keys = set(selected_keys)
        elif has_raw_ids or failed_raw_ids or result is not None or any(
                k in raw_for_key for k in selected_keys):
            succeeded_keys = {k for k in selected_keys if k in raw_for_key}
        else:
            succeeded_keys = set(selected_keys)
        failed_keys = [k for k in selected_keys if k not in succeeded_keys]
        raws = self._ordered_raws(selected, new_raws, raw_for_key)
        self._enrich_raw_locations(raws, raw_to_chunk)
        if result is None or extract_error is not None:
            result = ExtractionResult(
                doc_id=doc.doc_id, source=doc.doc_id, items=raws,
                failed_chunk_ids=[c.chunk_id for c, k in selected if k in failed_keys])
        else:
            result.items = raws
        return result, succeeded_keys, failed_keys

    @staticmethod
    def _seed_cached_raws(selected: list, all_cache: dict):
        raw_to_chunk = {}
        raw_for_key = {}
        for c, k in selected:
            if k in all_cache:
                raw = RawExtraction.from_cache_dict(all_cache[k])
                raw.chunk_id = c.chunk_id
                raw.chunk_index = c.chunk_index
                raw_for_key[k] = raw
                raw_to_chunk[id(raw)] = (c, k)
        return raw_to_chunk, raw_for_key

    @staticmethod
    def _map_new_raws(new_raws: list, failed_raw_ids: list, selected: list,
                      by_chunk_id: dict, raw_for_key: dict,
                      raw_to_chunk: dict, all_cache: dict) -> bool:
        legacy_all_success = False
        if new_raws and all(getattr(r, "chunk_id", "") for r in new_raws):
            for r in new_raws:
                pair = by_chunk_id.get(getattr(r, "chunk_id", ""))
                if pair is not None:
                    raw_for_key[pair[1]] = r
                    raw_to_chunk[id(r)] = pair
                    all_cache[pair[1]] = r.to_cache_dict()
        elif failed_raw_ids:
            failed_pairs = []
            for cid in failed_raw_ids:
                pair = by_chunk_id.get(cid)
                if pair is not None and pair not in failed_pairs:
                    failed_pairs.append(pair)
            uncached = [p for p in selected
                        if p[1] not in raw_for_key and p not in failed_pairs]
            for i, r in enumerate(new_raws):
                if i < len(uncached):
                    raw_for_key[uncached[i][1]] = r
                    raw_to_chunk[id(r)] = uncached[i]
                    all_cache[uncached[i][1]] = r.to_cache_dict()
        elif new_raws:
            if len(new_raws) == len(selected) and not raw_for_key:
                for r, pair in zip(new_raws, selected):
                    raw_for_key[pair[1]] = r
                    raw_to_chunk[id(r)] = pair
                    all_cache[pair[1]] = r.to_cache_dict()
            elif len(selected) == 1 and not raw_for_key:
                raw_for_key[selected[0][1]] = new_raws[0]
                raw_to_chunk[id(new_raws[0])] = selected[0]
                all_cache[selected[0][1]] = new_raws[0].to_cache_dict()
            else:
                legacy_all_success = True
        return legacy_all_success

    @staticmethod
    def _ordered_raws(selected: list, new_raws: list, raw_for_key: dict) -> list:
        raws = []
        seen_raw_ids = set()
        for _, k in selected:
            r = raw_for_key.get(k)
            if r is not None:
                raws.append(r)
                seen_raw_ids.add(id(r))
        for r in new_raws:
            if id(r) not in seen_raw_ids:
                raws.append(r)
        return raws

    @staticmethod
    def _enrich_raw_locations(raws: list, raw_to_chunk: dict) -> None:
        for r in raws:
            pair = raw_to_chunk.get(id(r))
            if pair is None:
                continue
            chunk = pair[0]
            r.source_hint = getattr(r, "source_hint", "") or chunk.source_hint
            for d in (r.facts + r.claims + r.concepts + r.entities):
                d["_src"] = d.get("_src") or chunk.content
                d["_chunk_id"] = chunk.chunk_id
                d["_chunk_index"] = chunk.chunk_index
                d["_char_start"] = chunk.char_start
                d["_char_end"] = chunk.char_end
                d["_page_start"] = chunk.page_start
                d["_page_end"] = chunk.page_end
                d["_source_hint"] = chunk.source_hint

    def _package_file_result(self, result, doc, source_title: str,
                             source_year: int, collection: str,
                             content_hash: str, domain: str):
        if domain:
            for item in result.all_claims():
                if not item.get("domain"):
                    item["domain"] = domain
        return self.packager.package(
            result,
            source_title = source_title,
            source_year  = source_year,
            source_id    = doc.source,
            collection   = collection,
            content_hash = content_hash,
        )

    def _save_package_failure(self, doc, source_title: str, content_hash: str,
                              total: int, prev: dict, plan: dict,
                              all_pairs: list, failed_keys: list, error) -> None:
        done = plan["done"]
        all_cache = plan["all_cache"]
        skipped_keys = [k for _, k in plan["not_selected"]]
        record = self._merge_ingest_record(prev, {
            "content_hash": content_hash, "source": doc.source,
            "source_title": source_title, "doc_id": doc.doc_id,
            "status": "partial" if done else "failed",
            "total_chunks": total, "completed_chunks": sorted(done),
            "failed_chunks": sorted(failed_keys),
            "skipped_chunks": skipped_keys,
            "chunk_map": self._chunk_map_state(
                all_pairs, done, set(all_cache), set(failed_keys),
                set(skipped_keys)),
            "chunk_results": dict(all_cache),
            "ku_ids": plan["prev_ku_ids"], "error": str(error)[:500],
        })
        self._save_ingest_record(content_hash, record)

    def _finalize_file_ingest(self, doc, source_title: str, content_hash: str,
                              total: int, all_pairs: list, prev: dict,
                              plan: dict, succeeded_keys: set, failed_keys: list,
                              new_kus: list) -> IngestOutcome:
        done = set(plan["done"]) | set(succeeded_keys)
        all_cache = plan["all_cache"]
        for k in done:
            all_cache.pop(k, None)
        failed_keys = sorted(set(failed_keys) - done)
        skipped_keys = [k for _, k in plan["not_selected"] if k not in done]
        remaining = [k for _, k in all_pairs if k not in done]
        if not remaining:
            status, failed_keys, skipped_keys = "complete", [], []
        else:
            status = "partial" if done else "failed"
        chunk_map = self._chunk_map_state(
            all_pairs, done, set(), set(failed_keys), set(skipped_keys))
        ku_ids = plan["prev_ku_ids"] + [ku.ku_id for ku in new_kus]
        err = ""
        if status != "complete":
            err = str(getattr(self.extractor, "_last_error", "") or "")[:500]
        record = self._merge_ingest_record(prev, {
            "content_hash": content_hash, "source": doc.source,
            "source_title": source_title, "doc_id": doc.doc_id,
            "status": status, "total_chunks": total,
            "completed_chunks": sorted(done),
            "failed_chunks": failed_keys,
            "skipped_chunks": skipped_keys,
            "chunk_map": chunk_map,
            "chunk_results": dict(all_cache),
            "ku_ids": ku_ids, "error": err,
        })
        self._save_ingest_record(content_hash, record)
        logger.info(
            "KDE 文件 pipeline 完成: status=%s chunks=%d/%d failed=%d skipped=%d kus=%d",
            status, len(done), total, len(failed_keys), len(skipped_keys), len(new_kus),
        )
        return IngestOutcome(
            kus=new_kus, status=status, content_hash=content_hash,
            doc_id=doc.doc_id, source=doc.source, source_title=source_title,
            total_chunks=total, completed_chunks=len(done),
            failed_chunks=failed_keys, skipped_chunks=skipped_keys, error=err,
        )

    @staticmethod
    def _merge_ingest_record(prev: dict, updates: dict) -> dict:
        rec = dict(prev or {})
        rec.update(updates)
        return rec

    def _run_pipeline(
        self,
        doc:          ParsedDocument,
        source_title: str,
        source_year:  int,
        domain:       str,
        collection:   str = "",
        content_hash: str = "",
        progress_cb=None,
        ingest_meta:  dict | None = None,
    ) -> list:
        logger.info(
            "KDE pipeline 开始: doc_id=%s title=%s sections=%d",
            doc.doc_id, doc.title,
            sum(len(ch.sections) for ch in doc.chapters),
        )

        # Stage 2a: Chunk
        chunks = self.chunker.chunk(doc)
        logger.info("Chunker: %d chunks", len(chunks))

        if not chunks:
            logger.warning("文档无有效内容: %s", doc.source)
            return []

        # 保护:超大文档(如整本电子书)会切出成百上千 chunk,每个都调一次 LLM,
        # 极慢且烧费用。超过上限时截断,只处理前 N 个,并警告。
        # 上限可经 HKC_MAX_CHUNKS_PER_DOC 覆盖;设 0 = 不限制(完整摄入)。
        _cap = _max_chunks_per_doc()
        if _cap > 0 and len(chunks) > _cap:
            logger.warning(
                "文档过大:切出 %d 个 chunk,超过单文档上限 %d。仅处理前 %d 个"
                "(约 %d 字符)。如需完整摄入,请调大 HKC_MAX_CHUNKS_PER_DOC"
                "(设 0 = 不限制,但耗时与费用会同步放大);"
                "注意同一文件重传会被内容去重拦截,补齐剩余部分需先拆分文件。",
                len(chunks), _cap, _cap, _cap * (MAX_CHARS - OVERLAP_CHARS),
            )
            chunks = chunks[:_cap]

        # Stage 2b: LLM 提取（有进度回调则带上；无则按旧签名调用,兼容 MockExtractor）
        if progress_cb is not None:
            result = self.extractor.extract(chunks, progress_cb=progress_cb)
        else:
            result = self.extractor.extract(chunks)
        logger.info(
            "Extractor: facts=%d claims=%d entities=%d concepts=%d",
            len(result.all_facts()), len(result.all_claims()),
            len(result.all_entities()), len(result.all_concepts()),
        )

        # 把 domain 注入 Claim（如果 LLM 没有填写 domain）
        if domain:
            for item in result.all_claims():
                if not item.get("domain"):
                    item["domain"] = domain

        # Stage 3 + 4: 关系发现 + 打包写入
        new_kus = self.packager.package(
            result,
            source_title = source_title,
            source_year  = source_year,
            source_id    = doc.source,   # 精确来源标识(如 memory:agent:finance:mem_001)
            collection   = collection,
            content_hash = content_hash,
            ingest_meta  = ingest_meta,
        )

        logger.info("KDE pipeline 完成: 写入 %d KU", len(new_kus))
        return new_kus

    def find_evidence_by_content_hash(self, content_hash: str):
        """按内容 SHA-256 指纹查找已摄入的文件 Evidence。命中返回 KU，否则 None。

        哈希存在 Evidence.extra["content_hash"]。单机少用户（几十本书）场景下
        全量遍历 Evidence 即可，简单可靠，无需引入额外索引存储。
        """
        if not content_hash:
            return None
        from hkc_core.models.enums import KUType
        for ku in self.store.query_by_type(
            KUType.EVIDENCE, status="active", limit=10_000_000
        ):
            if (getattr(ku, "extra", None) or {}).get("content_hash") == content_hash:
                return ku
        return None

    def is_duplicate_content(self, data: bytes) -> bool:
        """仅“已完整摄入”算重复；部分/失败/跳过状态允许续跑与补齐。"""
        content_hash = content_hash_of(data)
        state = self._load_ingest_record(content_hash)
        if state is not None:
            return state.get("status") == "complete"
        return self.find_evidence_by_content_hash(content_hash) is not None

    def _load_pdf(self, path: str) -> ParsedDocument:
        try:
            from .loaders.pdf_loader import PDFLoader
            return PDFLoader().load(path)
        except ImportError:
            # PyMuPDF 未安装，降级为纯文本提取
            logger.warning("PyMuPDF 未安装，PDF 降级为文本提取")
            import subprocess, shlex
            safe_path = shlex.quote(path)
            result = subprocess.run(
                ["python3", "-c",
                 f"import fitz; d=fitz.open({safe_path}); "
                 "print(chr(10).join(p.get_text() for p in d))"],
                capture_output=True, text=True
            )
            if result.returncode == 0:
                return MarkdownLoader().load_string(result.stdout, source=path)
            raise
