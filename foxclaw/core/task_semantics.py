"""轻量任务语义层：只做理解与证据，不做授权、不改终局。

提供最小跨域词典与 TaskContract 只读投影，连接实体→知识证据、约束→规则证据、
结果→验证断言、历史→验证证据（历史仅作证据）。本模块不消费确认 nonce、不调用
执行入口、不修改 TaskContext，输出条目的 authorization_effect/terminal_effect
恒为 none；PolicyGate、确认流程与 finish_gate 仍是唯一授权与终局裁决方。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass, field

ENV_ENABLED = "FOXCLAW_TASK_SEMANTICS"

SEMANTIC_BOUNDARY = {
    "read_only": True,
    "uses": ["understanding", "evidence"],
    "authorization_effect": "none",
    "terminal_effect": "none",
    "can_authorize": False,
    "can_decide_terminal": False,
}

_MAX_TEXT = 2000
_MAX_ENTITY_TEXT = 4000
_MAX_ENTITIES = 20
_MAX_CONSTRAINTS = 20
_MAX_LINKS = 24
_MAX_ASSERTIONS = 24
_MAX_SUMMARY = 240
_MAX_LINK_QUERIES = 10


def _enabled_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def semantic_layer_enabled(context: dict | None = None) -> bool:
    """默认关；context['_task_semantics'] 显式覆盖环境变量。"""
    ctx = context if isinstance(context, dict) else {}
    if "_task_semantics" in ctx:
        return _enabled_flag(ctx.get("_task_semantics"))
    return _enabled_flag(os.environ.get(ENV_ENABLED, ""))


def _clean(value, limit: int = _MAX_SUMMARY) -> str:
    text = "".join(ch for ch in str(value or "") if ch >= " " and ch != "\x7f")
    return " ".join(text.split())[:limit]


def _as_float(value, default: float = 0.5) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return max(0.0, min(1.0, f))


def _get(obj, *names, default=None):
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


# ─────────────────────────── 最小跨域词典 ───────────────────────────

@dataclass(frozen=True)
class GlossaryTerm:
    canonical: str
    kind: str
    aliases: tuple[str, ...]
    parent: str = ""
    description: str = ""
    hkc_domains: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"canonical": self.canonical, "kind": self.kind,
                "aliases": list(self.aliases), "parent": self.parent,
                "description": self.description,
                "hkc_domains": list(self.hkc_domains)}


BUILTIN_TERMS: tuple[GlossaryTerm, ...] = (
    GlossaryTerm("amount", "amount",
                 ("金额", "花费", "支出", "费用", "价格", "收入", "报销", "消费",
                  "付款", "收款", "花了", "多少钱"),
                 description="货币数量/交易金额", hkc_domains=("finance",)),
    GlossaryTerm("budget", "amount", ("预算", "额度", "限额"), parent="amount",
                 description="预算或额度上限", hkc_domains=("finance",)),
    GlossaryTerm("account", "account", ("账户", "账号", "余额", "银行卡", "钱包"),
                 description="资金账户/余额", hkc_domains=("finance",)),
    GlossaryTerm("category", "category", ("分类", "类别", "科目"),
                 description="财务/知识分类", hkc_domains=("finance",)),
    GlossaryTerm("merchant", "merchant", ("商户", "商家", "店铺", "收款方", "供应商"),
                 description="交易对象/供应商", hkc_domains=("finance",)),
    GlossaryTerm("date", "date",
                 ("截止日期", "截止时间", "日期", "时间", "今天", "明天", "后天",
                  "本周", "下周", "本月"),
                 description="日期/时间点或范围"),
    GlossaryTerm("itinerary", "itinerary", ("行程", "出差", "差旅", "路线", "日程", "会议"),
                 description="日程与行程安排", hkc_domains=("itinerary",)),
    GlossaryTerm("waypoint", "waypoint", ("路点", "目的地", "酒店", "车站", "机场", "景点"),
                 parent="itinerary", description="行程地点", hkc_domains=("itinerary",)),
    GlossaryTerm("file", "file", ("文件夹", "文件", "文档", "表格", "报告", "笔记",
                                  "附件", "目录"),
                 description="文件/目录等产物", hkc_domains=("office",)),
    GlossaryTerm("app", "app", ("应用", "程序", "窗口", "软件", "浏览器", "记事本", "计算器"),
                 description="桌面应用/窗口"),
    GlossaryTerm("task", "task", ("任务", "事项", "待办", "目标", "步骤"),
                 description="任务/待办事项"),
    GlossaryTerm("knowledge", "knowledge", ("知识", "概念", "知识点", "资料", "课程",
                                            "复习", "学习"),
                 description="学习/知识内容", hkc_domains=("office", "learning")),
    GlossaryTerm("rule", "rule", ("规则", "制度", "规定", "政策", "约束", "要求", "限制", "审批"),
                 description="制度/规则/审批约束"),
)


@dataclass
class EntityRef:
    canonical: str
    kind: str = "unresolved"
    surface: str = ""
    alias: str = ""
    parent: str = ""
    source: str = "glossary"
    confidence: float = 0.9
    knowledge_refs: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"canonical": self.canonical, "kind": self.kind,
                "surface": self.surface, "alias": self.alias,
                "parent": self.parent, "source": self.source,
                "confidence": round(float(self.confidence), 3),
                "knowledge_refs": list(self.knowledge_refs[:8])}


class Glossary:
    """术语词典：确定性别名匹配，最长别名优先；可追加自定义术语。"""

    version = 1

    def __init__(self, terms: list | tuple | None = None):
        self._terms: dict[str, GlossaryTerm] = {}
        for term in BUILTIN_TERMS:
            self._terms[term.canonical] = term
        for item in terms or ():
            term = item if isinstance(item, GlossaryTerm) else self._to_term(item)
            if term is not None:
                self._terms[term.canonical] = term
        self._aliases = sorted(
            ((alias.lower(), alias, term)
             for term in self._terms.values() for alias in term.aliases),
            key=lambda x: (-len(x[0]), x[0]),
        )

    @staticmethod
    def _to_term(item) -> GlossaryTerm | None:
        if not isinstance(item, dict):
            return None
        canonical = _clean(item.get("canonical"), 64)
        kind = _clean(item.get("kind") or canonical, 32)
        aliases = tuple(_clean(a, 64) for a in (item.get("aliases") or []) if _clean(a, 64))
        if not canonical or not aliases:
            return None
        return GlossaryTerm(
            canonical=canonical, kind=kind, aliases=aliases,
            parent=_clean(item.get("parent"), 64),
            description=_clean(item.get("description"), 200),
            hkc_domains=tuple(_clean(d, 32) for d in (item.get("hkc_domains") or []) if _clean(d, 32)),
        )

    def lookup(self, name: str) -> GlossaryTerm | None:
        key = str(name or "").strip()
        if not key:
            return None
        term = self._terms.get(key)
        if term is not None:
            return term
        low = key.lower()
        for alias_low, _alias, term in self._aliases:
            if alias_low == low:
                return term
        return None

    def display(self, name: str) -> str:
        term = self.lookup(name)
        return _clean(term.aliases[0] if term and term.aliases else name, 64)

    def domains(self, name: str) -> tuple:
        term = self.lookup(name)
        return tuple(term.hkc_domains) if term else ()

    def terms(self) -> list[dict]:
        return [t.to_dict() for t in self._terms.values()]

    def resolve(self, text: str, *, limit: int = _MAX_ENTITIES) -> list[EntityRef]:
        raw = str(text or "")
        if not raw:
            return []
        raw = raw[:_MAX_ENTITY_TEXT]
        low = raw.lower()
        found = []
        for alias_low, alias, term in self._aliases:
            if not alias_low:
                continue
            start = 0
            while len(found) < limit * 8:
                idx = low.find(alias_low, start)
                if idx < 0:
                    break
                found.append((idx, idx + len(alias_low), alias, term))
                start = idx + max(1, len(alias_low))
        found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        spans: list[tuple[int, int]] = []
        out: list[EntityRef] = []
        seen: set[str] = set()
        for start, end, alias, term in found:
            if any(not (end <= s or start >= e) for s, e in spans):
                continue
            spans.append((start, end))
            if term.canonical in seen:
                continue
            seen.add(term.canonical)
            out.append(EntityRef(
                canonical=term.canonical, kind=term.kind,
                surface=_clean(raw[start:end], 80), alias=_clean(alias, 64),
                parent=term.parent, source="glossary", confidence=0.9,
            ))
            if len(out) >= limit:
                break
        return out


_DEFAULT_GLOSSARY: Glossary | None = None


def default_glossary() -> Glossary:
    global _DEFAULT_GLOSSARY
    if _DEFAULT_GLOSSARY is None:
        _DEFAULT_GLOSSARY = Glossary()
    return _DEFAULT_GLOSSARY


def _resolve_entities(glossary: Glossary, text: str, limit: int = _MAX_ENTITIES) -> list[EntityRef]:
    return glossary.resolve(text, limit=limit)


def _provided_entities(glossary: Glossary, raw_entities) -> list[EntityRef]:
    out: list[EntityRef] = []
    for item in list(raw_entities or [])[:_MAX_ENTITIES]:
        if isinstance(item, EntityRef):
            out.append(item)
            continue
        if isinstance(item, dict):
            surface = _clean(item.get("surface") or item.get("canonical") or "", 80)
            if not surface:
                continue
            term = glossary.lookup(item.get("canonical") or surface)
            out.append(EntityRef(
                canonical=_clean(item.get("canonical") or (term.canonical if term else surface), 64),
                kind=_clean(item.get("kind") or (term.kind if term else "unresolved"), 32),
                surface=surface, alias="",
                parent=term.parent if term else "",
                source=_clean(item.get("source") or "provided", 32),
                confidence=_as_float(item.get("confidence"), 0.75),
            ))
            continue
        surface = _clean(item, 80)
        if not surface:
            continue
        matched = glossary.resolve(surface, limit=1)
        if matched:
            entity = matched[0]
            entity.surface = surface
            entity.source = "provided"
            out.append(entity)
        else:
            out.append(EntityRef(canonical=surface[:64], kind="unresolved",
                                 surface=surface, source="provided", confidence=0.5))
    return out


# ─────────────────────────── 约束线索（仅证据） ───────────────────────────

_AMOUNT_MAX = re.compile(
    r"(?:不超过|不高于|最多|至多|上限(?:为|是)?|封顶)\s*"
    r"(?:人民币|RMB|CNY)?\s*[￥¥]?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?", re.I)
_AMOUNT_MIN = re.compile(
    r"(?:不少于|不低于|至少|最低|下限(?:为|是)?)\s*"
    r"(?:人民币|RMB|CNY)?\s*[￥¥]?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?", re.I)


def parse_constraint_hints(text: str) -> list[dict]:
    """从约束文本里抽确定性检查线索；只提供线索，不执行、不放行、不改门禁。"""
    raw = str(text or "")
    out: list[dict] = []
    seen: set[tuple] = set()
    for op, pattern in (("max", _AMOUNT_MAX), ("min", _AMOUNT_MIN)):
        for m in pattern.finditer(raw):
            try:
                value = float(m.group(1))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            key = (op, round(value, 6))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "checker": "amount_limit", "op": op, "value": round(value, 2),
                "enforced": False, "uses": ["understanding", "evidence"],
                "authorization_effect": "none", "terminal_effect": "none",
            })
            if len(out) >= 4:
                return out
    return out


@dataclass
class ConstraintRef:
    id: str
    text: str
    entities: list = field(default_factory=list)
    check_hints: list = field(default_factory=list)
    knowledge_refs: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "text": self.text,
                "entities": list(self.entities[:8]),
                "check_hints": list(self.check_hints[:4]),
                "knowledge_refs": list(self.knowledge_refs[:8]),
                "uses": ["understanding", "evidence"],
                "authorization_effect": "none",
                "terminal_effect": "none"}


# ─────────────────────────── 证据连接与断言 ───────────────────────────

@dataclass
class EvidenceLink:
    id: str
    kind: str               # entity_knowledge | constraint_rule | history_memory
    subject_id: str
    query: str
    title: str
    ref: str
    source: str
    origin: str
    summary: str = ""
    confidence: float | None = None
    knowledge_status: str = ""
    taint: str = "knowledge"
    uses: list = field(default_factory=lambda: ["understanding", "evidence"])
    historical_only: bool = False

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "subject_id": self.subject_id,
                "query": self.query, "title": self.title, "ref": self.ref,
                "source": self.source, "origin": self.origin,
                "summary": self.summary,
                "confidence": (round(float(self.confidence), 3)
                               if self.confidence is not None else None),
                "knowledge_status": self.knowledge_status,
                "taint": self.taint, "uses": list(self.uses),
                "historical_only": bool(self.historical_only),
                "authorization_effect": "none", "terminal_effect": "none"}


@dataclass
class VerificationAssertion:
    id: str
    kind: str               # tool_evidence | knowledge_reference | history_reference
    ref: str
    source: str
    status: str
    subject_id: str = ""
    note: str = ""
    uses: list = field(default_factory=lambda: ["evidence"])
    historical_only: bool = False

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "ref": self.ref,
                "source": self.source, "status": self.status,
                "subject_id": self.subject_id, "note": self.note,
                "uses": list(self.uses),
                "historical_only": bool(self.historical_only),
                "authorization_effect": "none", "terminal_effect": "none"}


@dataclass
class TaskContract:
    task_id: str = ""
    goal: str = ""
    intent: str = ""
    intent_source: str = "none"
    entities: list = field(default_factory=list)
    constraints: list = field(default_factory=list)
    plan: dict = field(default_factory=dict)
    acceptance_criteria: list = field(default_factory=list)
    verification: dict = field(default_factory=lambda: {"existing": {}, "assertions": []})
    artifacts: list = field(default_factory=list)
    evidence_links: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    boundary: dict = field(default_factory=lambda: dict(SEMANTIC_BOUNDARY))

    @property
    def can_authorize(self) -> bool:
        return False

    @property
    def can_decide_terminal(self) -> bool:
        return False

    def entity_ids(self) -> list[str]:
        return [e.canonical for e in self.entities]

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "intent": self.intent,
            "intent_source": self.intent_source,
            "entities": [e.to_dict() for e in self.entities[:_MAX_ENTITIES]],
            "constraints": [c.to_dict() for c in self.constraints[:_MAX_CONSTRAINTS]],
            "plan": dict(self.plan or {}),
            "acceptance_criteria": list(self.acceptance_criteria[:_MAX_CONSTRAINTS]),
            "verification": {
                "existing": dict((self.verification or {}).get("existing") or {}),
                "assertions": [
                    a.to_dict() if hasattr(a, "to_dict") else dict(a)
                    for a in ((self.verification or {}).get("assertions") or [])[:_MAX_ASSERTIONS]
                ],
            },
            "artifacts": list(self.artifacts[:_MAX_CONSTRAINTS]),
            "evidence_links": [l.to_dict() for l in self.evidence_links[:_MAX_LINKS]],
            "boundary": dict(self.boundary),
            "warnings": list(self.warnings[:8]),
        }


def _snapshot_tc(tc) -> dict:
    if tc is None:
        return {}
    try:
        if hasattr(tc, "to_dict"):
            snap = tc.to_dict()
            return snap if isinstance(snap, dict) else {}
    except Exception:
        return {}
    return dict(tc) if isinstance(tc, dict) else {}


def _normalize_plan(plan) -> dict:
    if not plan:
        return {}
    if isinstance(plan, dict):
        raw_steps = plan.get("steps") or []
        flow = plan.get("flow") or plan.get("flow_type") or "single"
        multi = plan.get("multi_step")
    else:
        tasks = getattr(plan, "tasks", None) or []
        raw_steps = []
        for task in tasks:
            raw_steps.append(getattr(task, "name", None)
                             or getattr(task, "id", None) or str(task))
        flow = getattr(plan, "flow_type", None) or getattr(plan, "flow", "single")
        multi = len(raw_steps) > 1
    steps = [_clean(s, 200) for s in list(raw_steps)[:20] if _clean(s, 200)]
    if not steps:
        return {}
    return {"steps": steps, "flow": _clean(flow, 32) or "single",
            "multi_step": bool(multi) if multi is not None else len(steps) > 1}


def _normalize_existing_verification(verification) -> dict:
    if not isinstance(verification, dict):
        return {}
    out = {}
    for key in ("status", "passed", "tool_calls", "verified", "unverified",
                "failed", "nodes", "warns", "max_delta", "last_delta"):
        if key in verification and verification[key] is not None:
            value = verification[key]
            out[key] = value if isinstance(value, (bool, int, float, str)) else _clean(value, 64)
    if "evidence" in verification and isinstance(verification["evidence"], list):
        out["evidence_count"] = len(verification["evidence"])
    return out


def build_task_contract(tc, *, glossary: Glossary | None = None, entities=None,
                        plan=None, intent: str = "", task_text: str = "",
                        verification: dict | None = None) -> TaskContract:
    """从 TaskContext 构建只读轻量契约；不修改原对象，不生成授权/终局结论。"""
    glossary = glossary or default_glossary()
    snap = _snapshot_tc(tc)
    goal = _clean(snap.get("goal") or task_text or "", _MAX_TEXT)
    task_id = _clean(snap.get("task_id") or "", 128)

    refs: dict[str, EntityRef] = {}
    for entity in _provided_entities(glossary, entities):
        refs.setdefault(entity.canonical, entity)
    for text in [goal, *(str(c) for c in (snap.get("constraints") or []))]:
        for entity in _resolve_entities(glossary, text):
            refs.setdefault(entity.canonical, entity)
    plan_norm = _normalize_plan(plan)
    for step in plan_norm.get("steps") or []:
        for entity in _resolve_entities(glossary, step):
            refs.setdefault(entity.canonical, entity)
    entity_list = list(refs.values())[:_MAX_ENTITIES]

    constraints: list[ConstraintRef] = []
    raw_cons = snap.get("constraints") or []
    for idx, raw in enumerate(list(raw_cons)[:_MAX_CONSTRAINTS]):
        if isinstance(raw, dict):
            text = raw.get("text") or raw.get("constraint") or ""
        else:
            text = raw
        text_clean = _clean(text, 500)
        if not text_clean:
            continue
        c_entities = [e.canonical for e in _resolve_entities(glossary, text_clean)]
        constraints.append(ConstraintRef(
            id=f"c{idx + 1}", text=text_clean,
            entities=c_entities,
            check_hints=parse_constraint_hints(text_clean),
        ))

    if intent:
        intent_text, intent_source = _clean(intent, 120), "provided"
    elif entity_list:
        intent_text = "+".join(sorted({e.kind for e in entity_list if e.kind})[:6])
        intent_source = "glossary_types"
    else:
        intent_text, intent_source = "", "none"

    criteria = []
    for item in list(snap.get("acceptance_criteria") or [])[:_MAX_CONSTRAINTS]:
        if isinstance(item, dict):
            criteria.append({k: (_clean(v, 500) if isinstance(v, str) else v)
                             for k, v in item.items() if k in ("id", "kind", "text", "result")})
    artifacts = []
    for item in list(snap.get("artifacts") or [])[:_MAX_CONSTRAINTS]:
        if isinstance(item, dict):
            artifacts.append({"kind": _clean(item.get("kind"), 32),
                              "ref": _clean(item.get("ref"), 300)})

    return TaskContract(
        task_id=task_id, goal=goal,
        intent=intent_text, intent_source=intent_source,
        entities=entity_list, constraints=constraints,
        plan=plan_norm, acceptance_criteria=criteria,
        verification={"existing": _normalize_existing_verification(verification),
                      "assertions": []},
        artifacts=artifacts,
    )


def _normalize_knowledge_hit(hit, *, default_source: str, index: int) -> dict | None:
    title = _clean(_get(hit, "name", "title", "fact", default=""), 120)
    summary = _clean(_get(hit, "summary", "fact", "content", "snippet", "text", default=""),
                     _MAX_SUMMARY)
    if not title and not summary:
        return None
    status = _clean(_get(hit, "claim_status", "status", default=""), 32).lower()
    if status in ("superseded", "rejected", "deleted"):
        return None
    ref = _clean(_get(hit, "ku_id", "id", "ref", default=""), 128)
    if not ref:
        digest = hashlib.sha1((title + "\n" + summary).encode("utf-8", "ignore")).hexdigest()[:12]
        ref = f"anon:{digest}"
    source = _clean(_get(hit, "source", default=default_source), 32) or default_source
    origin = _clean(_get(hit, "origin", default=""), 160)
    if not origin:
        origin = f"{source}:{ref}"
    conf_raw = _get(hit, "epistemic_confidence", "confidence", default=None)
    confidence = None if conf_raw is None else _as_float(conf_raw, 0.0)
    return {"title": title or summary[:80], "summary": summary, "ref": ref,
            "source": source, "origin": origin,
            "confidence": confidence,
            "knowledge_status": status,
            "index": index}


def _query_knowledge(query: str, *, knowledge_search=None, hkc_client=None,
                     top_k: int = 2) -> list[dict]:
    q = _clean(query, 200)
    if not q:
        return []
    limit = max(1, min(5, int(top_k or 2)))
    try:
        if hkc_client is not None and callable(getattr(hkc_client, "search", None)):
            raw = hkc_client.search(q, mode="hybrid", top_k=limit)
            default_source = "hkc"
        elif callable(knowledge_search):
            raw = knowledge_search(q, top_k=limit)
            default_source = "knowledge"
        else:
            return []
    except Exception:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for idx, hit in enumerate(raw[:limit]):
        norm = _normalize_knowledge_hit(hit, default_source=default_source, index=idx)
        if norm is not None:
            out.append(norm)
    return out


def _add_link(contract: TaskContract, link: EvidenceLink) -> bool:
    if len(contract.evidence_links) >= _MAX_LINKS:
        return False
    if any(existing.id == link.id for existing in contract.evidence_links):
        return False
    contract.evidence_links.append(link)
    return True


def link_entities_knowledge(contract: TaskContract, *, glossary: Glossary | None = None,
                            knowledge_search=None, hkc_client=None,
                            top_k: int = 2) -> list[dict]:
    """实体 → HKC 知识证据；只读、有界、fail-safe。"""
    glossary = glossary or default_glossary()
    links: list[dict] = []
    cache: dict[str, list[dict]] = {}
    try:
        for entity in contract.entities[:_MAX_LINK_QUERIES]:
            if entity.kind == "unresolved" or glossary.lookup(entity.canonical) is None:
                continue
            display = glossary.display(entity.canonical)
            query = _clean(f"{display} {entity.surface}".strip(), 200)
            if query not in cache:
                cache[query] = _query_knowledge(
                    query, knowledge_search=knowledge_search,
                    hkc_client=hkc_client, top_k=top_k)
            for hit in cache[query]:
                ref_id = f"ek:{entity.canonical}:{hit['source']}:{hit['ref']}"
                link = EvidenceLink(
                    id=ref_id[:180], kind="entity_knowledge",
                    subject_id=entity.canonical, query=query,
                    title=hit["title"], ref=hit["ref"], source=hit["source"],
                    origin=hit["origin"], summary=hit["summary"],
                    confidence=hit["confidence"],
                    knowledge_status=hit.get("knowledge_status", ""),
                    taint="knowledge",
                    uses=["understanding", "evidence"],
                )
                if _add_link(contract, link):
                    ref_key = f"{hit['source']}:{hit['ref']}"
                    if ref_key not in entity.knowledge_refs:
                        entity.knowledge_refs.append(ref_key)
                    links.append(link.to_dict())
    except Exception as e:
        contract.warnings.append(f"entity_knowledge_failed:{type(e).__name__}")
    return links


def link_constraints_knowledge(contract: TaskContract, *, glossary: Glossary | None = None,
                               knowledge_search=None, hkc_client=None,
                               top_k: int = 2) -> list[dict]:
    """约束 → HKC 规则/制度证据；只提供可追踪引用，不执行约束或改门禁。"""
    glossary = glossary or default_glossary()
    links: list[dict] = []
    cache: dict[str, list[dict]] = {}
    try:
        for constraint in contract.constraints[:_MAX_LINK_QUERIES]:
            query = _clean(constraint.text, 200)
            if query not in cache:
                cache[query] = _query_knowledge(
                    query, knowledge_search=knowledge_search,
                    hkc_client=hkc_client, top_k=top_k)
            for hit in cache[query]:
                ref_id = f"ck:{constraint.id}:{hit['source']}:{hit['ref']}"
                link = EvidenceLink(
                    id=ref_id[:180], kind="constraint_rule",
                    subject_id=constraint.id, query=query,
                    title=hit["title"], ref=hit["ref"], source=hit["source"],
                    origin=hit["origin"], summary=hit["summary"],
                    confidence=hit["confidence"],
                    knowledge_status=hit.get("knowledge_status", ""),
                    taint="knowledge",
                    uses=["understanding", "evidence"],
                )
                if _add_link(contract, link):
                    ref_key = f"{hit['source']}:{hit['ref']}"
                    if ref_key not in constraint.knowledge_refs:
                        constraint.knowledge_refs.append(ref_key)
                    links.append(link.to_dict())
    except Exception as e:
        contract.warnings.append(f"constraint_knowledge_failed:{type(e).__name__}")
    return links


def _normalize_memory_item(item, index: int) -> dict | None:
    if isinstance(item, str):
        summary = _clean(item, _MAX_SUMMARY)
        if not summary:
            return None
        digest = hashlib.sha1(summary.encode("utf-8", "ignore")).hexdigest()[:12]
        return {"ref": f"mem:{digest}", "title": summary[:80], "summary": summary,
                "origin": f"hmr:{digest}", "confidence": 0.5, "index": index}
    title = _clean(_get(item, "title", "name", default=""), 120)
    summary = _clean(_get(item, "content", "text", "summary", "fact", default=""), _MAX_SUMMARY)
    if not title and not summary:
        return None
    ref = _clean(_get(item, "id", "memory_id", "ref", "ku_id", default=""), 128)
    if not ref:
        digest = hashlib.sha1((title + "\n" + summary).encode("utf-8", "ignore")).hexdigest()[:12]
        ref = f"mem:{digest}"
    origin = _clean(_get(item, "origin", default=""), 160) or f"hmr:{ref}"
    return {"ref": ref, "title": title or summary[:80], "summary": summary,
            "origin": origin,
            "confidence": _as_float(_get(item, "confidence", "score", default=0.5)),
            "index": index}


def _recall_memories(memory_recall, query: str, top_k: int) -> list:
    if not callable(memory_recall):
        return []
    try:
        return memory_recall(query, top_k=top_k)
    except TypeError:
        try:
            return memory_recall(query, top_k)
        except Exception:
            return []
    except Exception:
        return []


def link_history_evidence(contract: TaskContract, *, memory_recall=None,
                          memory_items=None, top_k: int = 3) -> list[dict]:
    """HMR 历史 → 验证证据。历史仅作上下文/证据，不构成当前授权。"""
    links: list[dict] = []
    try:
        limit = max(1, min(8, int(top_k or 3)))
        query = _clean(contract.goal, 160)
        if not query and contract.entities:
            query = _clean(" ".join(e.surface or e.canonical for e in contract.entities[:5]), 160)
        if memory_items is None:
            raw_items = _recall_memories(memory_recall, query, limit) if query else []
        else:
            raw_items = list(memory_items or [])
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        if not isinstance(raw_items, (list, tuple)):
            raw_items = []
        for idx, item in enumerate(raw_items[:limit]):
            norm = _normalize_memory_item(item, idx)
            if norm is None:
                continue
            link = EvidenceLink(
                id=f"hm:{norm['ref']}"[:180], kind="history_memory",
                subject_id="history", query=query, title=norm["title"],
                ref=norm["ref"], source="hmr", origin=norm["origin"],
                summary=norm["summary"], confidence=norm["confidence"],
                knowledge_status=norm.get("knowledge_status", ""),
                taint="memory", uses=["evidence"], historical_only=True,
            )
            if _add_link(contract, link):
                links.append(link.to_dict())
    except Exception as e:
        contract.warnings.append(f"history_evidence_failed:{type(e).__name__}")
    return links


def _assertion_status(value) -> str:
    status = str(value or "").strip().lower()
    return status if status in ("verified", "unverified", "failed") else "unknown"


def derive_assertions(contract: TaskContract, *, verification: dict | None = None,
                      evidence=None) -> list[dict]:
    """汇总验证断言：复制既有工具核验结论，知识/历史一律 reference_only。"""
    try:
        if isinstance(verification, dict) and verification:
            contract.verification["existing"] = _normalize_existing_verification(verification)
        existing = dict(contract.verification.get("existing") or {})
        ev_list = evidence
        if ev_list is None:
            ev_list = (verification or {}).get("evidence") if isinstance(verification, dict) else None
        if not isinstance(ev_list, (list, tuple)):
            ev_list = []
        assertions: list[VerificationAssertion] = []
        for idx, item in enumerate(ev_list[:12]):
            if not isinstance(item, dict):
                continue
            tool = _clean(item.get("tool") or item.get("kind") or "tool", 64) or "tool"
            note = _clean(item.get("reason") or "", 200)
            refs = []
            for ref_item in list(item.get("evidence") or [])[:5]:
                if isinstance(ref_item, dict):
                    ra = _clean(ref_item.get("ref"), 200)
                    if ra:
                        refs.append({"kind": _clean(ref_item.get("kind"), 32), "ref": ra})
            assertions.append(VerificationAssertion(
                id=f"tv:{idx}:{tool}"[:180], kind="tool_evidence", ref=tool,
                source="verification", status=_assertion_status(item.get("status")),
                subject_id="tool", note=note, uses=["evidence"],
            ))
            if refs:
                assertions[-1].note = (note + " | refs:" + ",".join(r["ref"] for r in refs))[:240]

        link_budget = max(0, _MAX_ASSERTIONS - len(assertions))
        for link in contract.evidence_links:
            if link_budget <= 0:
                break
            if link.kind in ("entity_knowledge", "constraint_rule"):
                assertions.append(VerificationAssertion(
                    id=f"vk:{link.id}"[:180], kind="knowledge_reference",
                    ref=link.ref, source=link.source, status="reference_only",
                    subject_id=link.subject_id, note=_clean(link.title, 160),
                    uses=["understanding", "evidence"],
                ))
                link_budget -= 1
            elif link.kind == "history_memory":
                assertions.append(VerificationAssertion(
                    id=f"vh:{link.id}"[:180], kind="history_reference",
                    ref=link.ref, source=link.source, status="reference_only",
                    subject_id="history",
                    note=("historical evidence only; never authorization | "
                          + _clean(link.title, 130))[:240],
                    uses=["evidence"], historical_only=True,
                ))
                link_budget -= 1
        contract.verification["assertions"] = assertions[:_MAX_ASSERTIONS]
        contract.verification["existing"] = existing
    except Exception as e:
        contract.warnings.append(f"assertions_failed:{type(e).__name__}")
    return [a.to_dict() for a in contract.verification.get("assertions") or []
            if hasattr(a, "to_dict")]


def enrich_contract(contract: TaskContract, *, glossary: Glossary | None = None,
                    hkc_client=None, knowledge_search=None,
                    memory_recall=None, memory_items=None,
                    verification: dict | None = None, evidence=None,
                    top_k: int = 2, history_top_k: int = 3) -> TaskContract:
    """执行四条连接；每步 fail-safe，失败只记 warning，不影响理解/证据输出可用。"""
    link_entities_knowledge(contract, glossary=glossary,
                            knowledge_search=knowledge_search,
                            hkc_client=hkc_client, top_k=top_k)
    link_constraints_knowledge(contract, glossary=glossary,
                               knowledge_search=knowledge_search,
                               hkc_client=hkc_client, top_k=top_k)
    link_history_evidence(contract, memory_recall=memory_recall,
                          memory_items=memory_items, top_k=history_top_k)
    derive_assertions(contract, verification=verification, evidence=evidence)
    return contract


class SemanticLayer:
    """轻量语义层入口：构建只读契约并连接 HKC 知识与 HMR 历史证据。"""

    def __init__(self, *, glossary: Glossary | None = None, hkc_client=None,
                 knowledge_search=None, memory_recall=None,
                 top_k: int = 2, history_top_k: int = 3):
        self.glossary = glossary or default_glossary()
        self.hkc_client = hkc_client
        self.knowledge_search = knowledge_search
        self.memory_recall = memory_recall
        self.top_k = top_k
        self.history_top_k = history_top_k

    def build(self, tc, *, entities=None, plan=None, intent: str = "",
              task_text: str = "", verification: dict | None = None,
              evidence=None, memory_items=None) -> TaskContract:
        contract = build_task_contract(
            tc, glossary=self.glossary, entities=entities, plan=plan,
            intent=intent, task_text=task_text, verification=verification)
        return enrich_contract(
            contract, glossary=self.glossary, hkc_client=self.hkc_client,
            knowledge_search=self.knowledge_search, memory_recall=self.memory_recall,
            memory_items=memory_items, verification=None, evidence=evidence,
            top_k=self.top_k, history_top_k=self.history_top_k)


__all__ = [
    "ENV_ENABLED", "SEMANTIC_BOUNDARY", "GlossaryTerm", "BUILTIN_TERMS",
    "EntityRef", "Glossary", "default_glossary", "ConstraintRef",
    "EvidenceLink", "VerificationAssertion", "TaskContract",
    "parse_constraint_hints", "build_task_contract",
    "link_entities_knowledge", "link_constraints_knowledge",
    "link_history_evidence", "derive_assertions", "enrich_contract",
    "SemanticLayer", "semantic_layer_enabled",
]
