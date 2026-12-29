"""
hkc-search / hybrid.py
混合检索：BM25 + Vector 结果用 RRF（Reciprocal Rank Fusion）融合。

RRF 公式：score(d) = Σ 1 / (k + rank_i(d))
k = 60（标准值，平衡头部和尾部排名的影响）

三级检索策略：
  Cold  → BM25（关键词精确匹配）
  Warm  → Vector（语义相似）
  Hot   → Graph（关系链路）
  Hybrid → BM25 + Vector RRF（默认模式）
"""
from __future__ import annotations
import logging
import threading
from dataclasses import dataclass, field
from typing import Literal

from .bm25          import BM25Index
from .vector_search import VectorIndex
from .graph_search  import GraphSearch, GraphResult

logger = logging.getLogger(__name__)

RRF_K    = 60      # RRF 平滑常数
MAX_DOCS = 100     # 融合前每路最多取多少结果


@dataclass
class SearchResult:
    ku_id:   str
    score:   float   # 检索相关度（不是知识置信度）
    mode:    str     # bm25 | vector | graph | hybrid
    name:    str
    summary: str
    ku_type: str = ""
    rel_type: str = ""   # 图谱邻居场景下的关系类型
    claim_status: str = ""
    epistemic_confidence: float | None = None
    source_text: str = ""
    sources: list[str] = field(default_factory=list)
    supports: list[str] = field(default_factory=list)
    contradicts: list[str] = field(default_factory=list)
    conflict_refs: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    source_location: dict = field(default_factory=dict)


SearchMode = Literal["bm25", "vector", "graph", "hybrid"]


class HybridSearch:

    def __init__(
        self,
        graph_store,
        bm25_index:    BM25Index   | None = None,
        vector_index:  VectorIndex | None = None,
    ):
        self.store  = graph_store
        self.bm25   = bm25_index   or BM25Index()
        self.vector = vector_index or VectorIndex()
        self.graph  = GraphSearch(graph_store)
        # 索引读写锁:摄入线程 append_ku(改 bm25/faiss)会撞 HTTP 线程的 search;
        # faiss 并发 add+search 是未定义行为(可能崩)。RLock 序列化改与读。
        self._lock  = threading.RLock()
        # B2 写-写互斥锁:读(search/search_neighbors)持 _lock,写(append_ku/bulk/
        # update/remove/build_index)持 _write_lock —— 读-写不互斥,IndexBuildManager
        # 跑时 search 不再被堵。RLock 与 vector._write_lock 保持一致(允许嵌套)。
        self._write_lock = threading.RLock()

    # ── 主接口 ───────────────────────────────────────────────

    # 普通检索默认排除的状态（历史/已删除/争议）；PENDING 保留但带状态标记
    _INACTIVE_STATUSES = {"superseded", "rejected", "deleted", "disputed"}
    _HISTORY_STATUSES = {"superseded", "rejected", "deleted"}
    _INDEX_EXCLUDED_STATUSES = {"deleted"}

    def search(
        self,
        query:     str,
        mode:      SearchMode = "hybrid",
        top_k:     int = 10,
        domain:    str = "",
        ku_types:  list[str] | None = None,
        exclude_inactive: bool = True,
        include_disputed: bool = False,
        include_history: bool = False,
    ) -> list[SearchResult]:
        """
        统一搜索接口。
        mode: bm25 | vector | graph | hybrid（默认）
        domain: 限定领域
        ku_types: 限定 KU 类型，如 ["Claim", "Concept"]
        exclude_inactive: 排除历史/已删除/争议状态（默认 True；PENDING 仍召回并带标记）
        include_disputed: 显式包含 DISPUTED Claim（冲突调查/解释场景）
        include_history: 显式包含 SUPERSEDED / REJECTED Claim（历史查询）
        """
        with self._lock:      # 与 append_ku/build_index 互斥,防 faiss 并发 add+search
            if mode == "bm25":
                raw = self._bm25_search(query, top_k * 2)
            elif mode == "vector":
                raw = self._vector_search(query, top_k * 2)
            elif mode == "graph":
                raw = self._graph_search(query, top_k * 2)
            else:
                raw = self._hybrid_search(query, top_k * 2)

            # 过滤 domain / ku_types / 状态，并补全知识状态与证据字段
            filtered = self._filter(
                raw, domain, ku_types, exclude_inactive,
                include_disputed=include_disputed,
                include_history=include_history,
            )
            return filtered[:top_k]

    def search_neighbors(
        self,
        ku_id:     str,
        max_depth: int = 2,
        top_k:     int = 20,
        rel_types: list[str] | None = None,
        include_disputed: bool = False,
        include_history: bool = False,
    ) -> list[SearchResult]:
        """从指定 KU 出发做图谱邻居展开，默认按状态语义过滤并补全字段。"""
        with self._lock:
            graph_results = self.graph.search_neighbors(
                ku_id, max_depth=max_depth, top_k=top_k, rel_types=rel_types
            )
            results = [self._graph_to_search(r) for r in graph_results]
            return self._filter(
                results, "", None, True,
                include_disputed=include_disputed,
                include_history=include_history,
            )[:top_k]

    def find_path(self, from_id: str, to_id: str) -> list[str]:
        """两 KU 间最短路径。"""
        return self.graph.find_path(from_id, to_id)

    # ── 索引维护 ─────────────────────────────────────────────

    def build_index(self, kus: list | None = None) -> None:
        """
        从 GraphStore 全量构建 BM25 + 向量索引。
        kus 为 None 时从 store 加载。
        """
        if kus is None:
            # 不截断:SQLite LIMIT 巨大值 = 全量；早期 limit=10000 在 KU>1 万时会丢索引
            kus = self.store.query_all(limit=99999999)

        if not kus:
            logger.warning("GraphStore 为空，索引未构建")
            return

        logger.info("构建搜索索引，共 %d 条 KU", len(kus))
        with self._write_lock:
            self.bm25.build(kus)
            self.vector.build(kus)

    def append_ku(self, ku) -> None:
        """新 KU 写入后增量更新索引。"""
        with self._write_lock:
            self.bm25.append_ku(ku)
            self.vector.append_ku(ku)

    def append_bulk(self, kus: list) -> None:
        """批量追加(IndexBuildManager 冷构建期调)。
        B1+B2:持 _write_lock(不持 _lock),与读(search)不互斥。
        vector.append_bulk 内部 encode 锁外,仅 faiss.add 持 _write_lock(微秒)。
        bm25 同步全量重建(append_bulk 是大操作,bm25 重建比单条 append 累积更稳)。"""
        if not kus:
            return
        with self._write_lock:
            self.vector.append_bulk(kus)
            # bm25 重建(用 store 当前 active 状态)
            self._rebuild_bm25_from_store()

    # ── 各路检索 ─────────────────────────────────────────────

    def _bm25_search(self, query: str, top_k: int) -> list[SearchResult]:
        results = self.bm25.search(query, top_k=top_k)
        return [
            SearchResult(
                ku_id   = r.ku_id,
                score   = r.score,
                mode    = "bm25",
                name    = r.name,
                summary = r.summary,
            )
            for r in results
        ]

    def _vector_search(self, query: str, top_k: int) -> list[SearchResult]:
        results = self.vector.search(query, top_k=top_k)
        return [
            SearchResult(
                ku_id   = r.ku_id,
                score   = r.score,
                mode    = "vector",
                name    = r.name,
                summary = r.summary,
            )
            for r in results
        ]

    def _graph_search(self, query: str, top_k: int) -> list[SearchResult]:
        """
        图谱搜索：先用 BM25 找种子节点，再从种子展开邻居。
        """
        seeds = self.bm25.search(query, top_k=3)
        if not seeds:
            return []

        seen: set[str]         = set()
        all_results: list[SearchResult] = []

        for seed in seeds:
            graph_results = self.graph.search_neighbors(
                seed.ku_id, max_depth=2, top_k=top_k
            )
            for r in graph_results:
                if r.ku_id not in seen:
                    seen.add(r.ku_id)
                    all_results.append(self._graph_to_search(r))

        all_results.sort(key=lambda r: r.score, reverse=True)
        return all_results[:top_k]

    def _hybrid_search(self, query: str, top_k: int) -> list[SearchResult]:
        """
        RRF 融合 BM25 + 向量结果。
        """
        bm25_results   = self.bm25.search(query,   top_k=MAX_DOCS)
        vector_results = self.vector.search(query,  top_k=MAX_DOCS)

        # RRF 打分
        rrf_scores: dict[str, float] = {}

        for rank, r in enumerate(bm25_results):
            rrf_scores[r.ku_id] = rrf_scores.get(r.ku_id, 0) + 1.0 / (RRF_K + rank + 1)

        for rank, r in enumerate(vector_results):
            rrf_scores[r.ku_id] = rrf_scores.get(r.ku_id, 0) + 1.0 / (RRF_K + rank + 1)

        # 合并元数据
        meta: dict[str, tuple[str, str]] = {}
        for r in bm25_results:
            meta[r.ku_id] = (r.name, r.summary)
        for r in vector_results:
            if r.ku_id not in meta:
                meta[r.ku_id] = (r.name, r.summary)

        sorted_ids = sorted(rrf_scores, key=rrf_scores.get, reverse=True)

        results = []
        for ku_id in sorted_ids[:top_k]:
            name, summary = meta.get(ku_id, ("", ""))
            results.append(SearchResult(
                ku_id   = ku_id,
                score   = rrf_scores[ku_id],
                mode    = "hybrid",
                name    = name,
                summary = summary,
            ))
        return results

    # ── 过滤与转换 ───────────────────────────────────────────

    def _filter(
        self,
        results:  list[SearchResult],
        domain:   str,
        ku_types: list[str] | None,
        exclude_inactive: bool = True,
        *,
        include_disputed: bool = False,
        include_history: bool = False,
    ) -> list[SearchResult]:
        """按 domain / ku_types / 状态过滤，并补全状态、置信度与证据字段。"""
        filtered = []
        for r in results:
            ku = self.store.get(r.ku_id)
            if not ku:
                continue
            ku_type = getattr(getattr(ku, "ku_type", None), "value", "") or ""
            ku_status = str(getattr(ku, "status", "active") or "active").lower()
            if ku_status == "deleted":
                continue
            is_claim = ku_type == "Claim"
            extra = getattr(ku, "extra", None) or {}
            claim_status = (
                str(extra.get("claim_status", "pending") or "pending").lower()
                if is_claim else ""
            )
            if exclude_inactive:
                if not include_history and (
                    ku_status in self._HISTORY_STATUSES
                    or claim_status in self._HISTORY_STATUSES
                ):
                    continue
                if not include_disputed and (
                    ku_status == "disputed" or claim_status == "disputed"
                ):
                    continue
            if domain and ku.domain != domain:
                continue
            if ku_types and ku_type not in ku_types:
                continue
            r.ku_type = ku_type
            r.claim_status = claim_status
            r.epistemic_confidence = (
                float(ku.confidence) if is_claim and ku.confidence is not None else None
            )
            r.source_text = str(getattr(ku, "source_text", "") or "")
            r.sources = list(getattr(ku, "sources", []) or [])
            r.supports = list(getattr(ku, "supports", []) or [])
            r.contradicts = list(getattr(ku, "contradicts", []) or [])
            r.conflict_refs = list(getattr(ku, "conflict_refs", []) or [])
            loc = extra.get("source_location")
            r.source_location = dict(loc) if isinstance(loc, dict) else {}
            ev_ids = []
            for eid in list(r.supports) + list(r.sources):
                if eid and eid not in ev_ids:
                    ev_ids.append(eid)
            evidence = []
            for eid in ev_ids[:5]:
                ev = self.store.get(eid)
                if ev is None:
                    continue
                src_type = getattr(ev, "source_type", "")
                evidence.append({
                    "ku_id": ev.ku_id,
                    "name": getattr(ev, "name", ""),
                    "source": getattr(ev, "source", ""),
                    "source_type": getattr(src_type, "value", str(src_type or "")),
                    "summary": getattr(ev, "summary", ""),
                })
            r.evidence = evidence
            filtered.append(r)
        return filtered

    @staticmethod
    def _graph_to_search(r: GraphResult) -> SearchResult:
        return SearchResult(
            ku_id    = r.ku_id,
            score    = r.score,
            mode     = "graph",
            name     = r.name,
            summary  = r.summary,
            rel_type = getattr(r, "rel_type", ""),
        )

    # ── 阶段 B:索引增量更新入口 ────────────────────────────────────────

    def update_ku(self, ku) -> bool:
        """更新单条 KU 的向量。返回是否真发生编码(同 hash 跳过)。
        阶段 B:替代原先 append_ku 直接 add(会让 vector 含同 ku_id 多条 → 检索排序错乱)。
        B1+B2:持 _write_lock(不持 _lock),与读(search)不互斥。"""
        with self._write_lock:
            return self.vector.update_ku(ku)

    def remove_ku(self, ku_id: str) -> bool:
        """从 vector 删一条,同步 bm25 词条。返回是否真删了。
        bm25 重建比 vector 删除便宜(KU 全在内存词袋),用新 corpus 全量重建即可。
        B1+B2:持 _write_lock(不持 _lock),与读(search)不互斥。"""
        with self._write_lock:
            ok_v = self.vector.remove_ku(ku_id)
            if not ok_v:
                return False
            # bm25 重建:用 store 重拉活动 KU(去 deleted/superseded/disputed/rejected)
            self._rebuild_bm25_from_store()
            return True

    def _rebuild_bm25_from_store(self) -> None:
        """用 store 当前 active 状态重建 bm25。删除/状态机变更后调。
        bm25._rebuild_bm25() 已经处理 0 corpus 保护(_bm25=None,search 返 [])。"""
        try:
            kus = self.store.query_all(limit=99999999) if hasattr(self.store, "query_all") else []
        except Exception:
            kus = []
        # 只排除历史/删除状态；PENDING 与 DISPUTED 保留索引，由查询期状态语义控制
        active = [k for k in kus if str(getattr(k, "status", "active")).lower() not in self._INDEX_EXCLUDED_STATUSES]
        filtered = []
        for k in active:
            if k.ku_type.value == "Claim":
                cs = str(k.to_dict().get("extra", {}).get("claim_status", "pending")).lower()
                if cs in self._INDEX_EXCLUDED_STATUSES:
                    continue
            filtered.append(k)
        if not filtered:
            # B 阶段:用 bm25.clear() 替代旧版直接改私有状态,解耦封装
            self.bm25.clear()
            return
        self.bm25.build(filtered)
