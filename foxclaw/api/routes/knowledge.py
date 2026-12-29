"""知识核心(HKC)端点:同进程 DirectClient,惰性装配,缺依赖降级。

从 foxclaw/api.py 原样搬移(纯搬移,零行为变更)。共享 OS 实例经 `_api.current_os()`
晚绑定读取;路由用 `@app` 装饰器在 import 时注册。
"""

import asyncio

from fastapi import HTTPException
from pydantic import BaseModel

import foxclaw.api as _api
from .. import app


class KnowledgeSearchPayload(BaseModel):
    query: str
    mode: str = "hybrid"
    top_k: int = 10
    domain: str = ""
    include_disputed: bool = False
    include_history: bool = False


class KnowledgeIngestPayload(BaseModel):
    text: str
    source_title: str = ""
    domain: str = ""
    metadata: dict | None = None


def _hkc_or_none():
    """惰性取 HKCService;None 表示降级(未 vendor/缺依赖/装配失败)。"""
    try:
        return _api.os_instance().hkc
    except Exception:
        return None


try:
    from hkc_sdk.exceptions import HKCInsufficientCoverage as _HKCInsuffCov
except Exception:
    _HKCInsuffCov = None


@app.post("/api/knowledge/search")
async def knowledge_search(p: KnowledgeSearchPayload):
    """混合检索知识库。HKC 未启用或检索失败时返回空 hits(与整体降级哲学一致)。

    `semantic=false` 表示向量后端是伪向量(本地模型缺失时 auto 静默退化为 stub):
    检索照常返回结果,但那是 hash 向量算出的相似度,和语义无关。调用方必须据此
    判断命中"可不可信",不能把这种情况当成真实知识检索。
    """
    hkc = _hkc_or_none()
    if hkc is None or not hkc.available:
        return {"available": False, "hits": []}
    try:
        _ei = hkc.embedding_info
    except Exception:
        _ei = {}
    _flags = {"semantic": bool(_ei.get("semantic")),
              "embedding": _ei.get("backend", ""),
              "embedding_degraded": bool(_ei.get("degraded"))}
    try:
        search_kwargs = {}
        if p.include_disputed:
            search_kwargs["include_disputed"] = True
        if p.include_history:
            search_kwargs["include_history"] = True
        if search_kwargs:
            hits = await asyncio.to_thread(
                hkc.client.search, p.query, p.mode, p.top_k, p.domain,
                **search_kwargs)
        else:
            hits = await asyncio.to_thread(
                hkc.client.search, p.query, p.mode, p.top_k, p.domain)
    except Exception as e:
        return {"available": True, "hits": [], "error": str(e), **_flags}
    return {"available": True, "hits": [
        {
            "ku_id": h.ku_id,
            "score": h.score,
            "relevance_score": getattr(h, "score", None),
            "name": h.name,
            "summary": h.summary,
            "mode": h.mode,
            "ku_type": getattr(h, "ku_type", ""),
            "claim_status": getattr(h, "claim_status", "") or "",
            "epistemic_confidence": getattr(h, "epistemic_confidence", None),
            "source_text": getattr(h, "source_text", "") or "",
            "sources": list(getattr(h, "sources", []) or []),
            "supports": list(getattr(h, "supports", []) or []),
            "contradicts": list(getattr(h, "contradicts", []) or []),
            "conflict_refs": list(getattr(h, "conflict_refs", []) or []),
            "evidence": list(getattr(h, "evidence", []) or []),
            "source_location": dict(getattr(h, "source_location", {}) or {}),
        }
        for h in hits], **_flags}


@app.post("/api/knowledge/ingest")
async def knowledge_ingest(p: KnowledgeIngestPayload):
    """摄入文本 → KDE 抽取 KU → KEE 演化(守 Principle 07)。需配置 LLM;未配则抽取降级。"""
    hkc = _hkc_or_none()
    if hkc is None or not hkc.available:
        raise HTTPException(503, "HKC 未启用(未 vendor 或缺依赖)")
    try:
        ingest_kwargs = {"metadata": p.metadata} if p.metadata is not None else {}
        res = await asyncio.to_thread(
            hkc.client.ingest_text, p.text, p.source_title, p.domain,
            **ingest_kwargs)
        return {"ku_count": res.ku_count, "ku_ids": res.ku_ids, "counts": res.counts}
    except Exception as e:
        msg = str(e).strip() or e.__class__.__name__
        raise HTTPException(502, f"摄入失败:{msg}")


@app.get("/api/knowledge/recent")
async def knowledge_recent(limit: int = 10):
    """最近录入的知识单元。右栏「最近知识」看前 10 条,知识库面板看全量。

    只读、无 LLM。短知识经 `/api/knowledge/ingest` 进来,长文档走知识星球(3D 图谱);
    两边落的是同一个图库,所以这里能看到全部新增 KU 而不只是「短知识」。

    为什么不复用 HKC 的 `/knowledge/graph`:那条路径的 KUResponse 不带 created_at
    (schema 里没有),无法按时间倒序。这里直接读已装配容器的 graph_store 拿原始
    KU 对象(带 created_at),避免为了排序去改 vendor 里的公开 schema。
    """
    hkc = _hkc_or_none()
    if hkc is None or not hkc.available:
        return {"available": False, "total": 0, "kus": []}
    try:
        store = hkc.container.graph_store
        kus = await asyncio.to_thread(store.query_all, 4000)
    except Exception as e:
        return {"available": True, "total": 0, "kus": [], "error": str(e)}

    kus.sort(key=lambda k: getattr(k, "created_at", "") or "", reverse=True)
    n = max(1, min(int(limit or 10), 200))
    return {"available": True, "total": len(kus), "kus": [
        {"ku_id": ku.ku_id, "ku_type": ku.ku_type.value, "name": ku.name,
         "summary": ku.summary or "", "domain": ku.domain or "",
         "created_at": getattr(ku, "created_at", "") or "",
         "tags": list(ku.tags or [])}
        for ku in kus[:n]]}


@app.get("/api/knowledge/abilities")
async def knowledge_abilities():
    """列出可编译的能力 key(来自 ACE skill_taxonomy)。只读、确定性、无 LLM。"""
    hkc = _hkc_or_none()
    if hkc is None or not hkc.available:
        return {"available": False, "abilities": []}
    try:
        keys = await asyncio.to_thread(hkc.client.list_abilities)
    except Exception as e:
        return {"available": True, "abilities": [], "error": str(e)}
    return {"available": True, "abilities": list(keys)}


@app.get("/api/knowledge/ability/{ability_key}")
async def knowledge_ability(ability_key: str):
    """编译一个能力,返回 coverage/skills/workflows。**证据驱动 gate**:知识覆盖不足时
    返回 `sufficient=False` + coverage/missing_skills——这不是错误,是"知识还不足以具备该能力"
    (Foxclaw 证据驱动哲学:没根据的能力不予授予)。只读、无 LLM。"""
    hkc = _hkc_or_none()
    if hkc is None or not hkc.available:
        return {"available": False}
    try:
        ab = await asyncio.to_thread(hkc.client.compile_ability, ability_key)
    except Exception as e:
        if _HKCInsuffCov is not None:
            is_insufficient = isinstance(e, _HKCInsuffCov)
        else:
            is_insufficient = hasattr(e, "missing_skills")
        if is_insufficient:
            return {"available": True, "sufficient": False,
                    "coverage": getattr(e, "coverage", {}),
                    "missing_skills": getattr(e, "missing_skills", []),
                    "reason": str(e)}
        raise HTTPException(404, f"能力编译失败(未知 key 或图错误): {e}")
    return {"available": True, "sufficient": True, "ability": {
        "ability_key": ab.ability_key, "display_name": ab.display_name,
        "domain": ab.domain, "coverage": ab.coverage, "version": ab.version,
        "skills": [{"skill_key": s.skill_key, "display_name": s.display_name,
                    "coverage": s.coverage, "concept_hits": s.concept_hits}
                   for s in ab.skills],
        "workflows": ab.workflows}}
