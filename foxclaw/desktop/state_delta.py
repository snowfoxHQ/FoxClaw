"""桌面感知增量层：UIA 控件/OCR 文本行读一次、稳定引用、动作只回变化。

只减少送入模型的观察文本量；不改变观察授权、不缓存授权结论、不替代执行前的
确定性元素重查。所有输出仍经统一观察边界的 wrap_untrusted 包装。
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid

_MAX_KEYS = 8
_MAX_ITEMS = 256
_MAX_REFS = 64
_MAX_SUMMARY = 1600

_UIA_FIELDS = ("index", "name", "type", "automation_id", "class", "rect", "value")
_OCR_FIELDS = ("text",)


def _short_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _rect_of(line: dict) -> list:
    words = line.get("words") if isinstance(line, dict) else None
    if isinstance(words, list) and words and isinstance(words[0], dict):
        return words[0].get("rect") or []
    return []


def _norm_uia(elements) -> list[dict]:
    out = []
    for e in elements or []:
        if not isinstance(e, dict):
            continue
        try:
            idx = int(e.get("index"))
        except (TypeError, ValueError):
            continue
        item = {"index": idx}
        for key in ("name", "type", "automation_id", "class", "value"):
            item[key] = str(e.get(key, "") or "")
        rect = e.get("rect")
        item["rect"] = list(rect) if isinstance(rect, (list, tuple)) else []
        out.append(item)
        if len(out) >= _MAX_ITEMS:
            break
    return out


def _norm_ocr(lines) -> list[dict]:
    out = []
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        out.append({"text": str(line.get("text", "") or ""),
                    "rect": _rect_of(line)})
        if len(out) >= _MAX_ITEMS:
            break
    return out


def _identity(source: str, item: dict) -> str:
    if source == "uia":
        aid = str(item.get("automation_id", "") or "")
        if aid:
            return "aid:" + aid
        return "|".join(("", str(item.get("name", "") or ""),
                         str(item.get("type", "") or ""),
                         str(item.get("class", "") or "")))
    return "text:" + str(item.get("text", ""))


def stable_ref(source: str, item: dict) -> str:
    """由身份确定性派生稳定引用（不含序号，供外部对照使用）。"""
    return f"{source}:{_short_hash(_identity(source, item))}"


def _assign_refs(source: str, items: list[dict]) -> dict[str, dict]:
    """稳定引用：由身份确定性派生；重名时附出现序号，避免 ref 冲突。"""
    seen: dict[str, int] = {}
    out = {}
    for item in items:
        ident = _identity(source, item)
        n = seen.get(ident, 0)
        seen[ident] = n + 1
        base = f"{source}:{_short_hash(ident)}"
        ref = base if n == 0 else f"{base}-{n}"
        out[ref] = dict(item, ref=ref)
    return out


def _diff(before: dict[str, dict], after: dict[str, dict],
          *, baseline: bool) -> tuple[list[dict], dict[str, int], int]:
    items = []
    refs = {}
    unchanged = 0
    for ref, cur in after.items():
        if baseline:
            row = dict(cur, status="baseline")
            items.append(row)
            refs[ref] = cur.get("index", 0) if "index" in cur else cur.get("text", "")
            continue
        prev = before.get(ref)
        if prev is None:
            items.append(dict(cur, status="added"))
            refs[ref] = cur.get("index", 0) if "index" in cur else cur.get("text", "")
        elif any(prev.get(f) != cur.get(f) for f in
                 (_UIA_FIELDS if "index" in cur else _OCR_FIELDS)):
            items.append(dict(cur, status="changed"))
            refs[ref] = cur.get("index", 0) if "index" in cur else cur.get("text", "")
        else:
            unchanged += 1
    if not baseline:
        for ref, prev in before.items():
            if ref not in after:
                items.append(dict(prev, status="removed"))
    return items, refs, unchanged


def _summary(source: str, mode: str, items: list[dict], unchanged: int,
             total: int) -> str:
    added = sum(1 for i in items if i.get("status") in ("added", "baseline"))
    changed = sum(1 for i in items if i.get("status") == "changed")
    removed = sum(1 for i in items if i.get("status") == "removed")
    head = (f"{source} {'baseline' if mode == 'baseline' else 'delta'}: "
            f"total={total}, added={added}, changed={changed}, "
            f"removed={removed}, unchanged={unchanged}")
    lines = [head]
    for item in items[:24]:
        if source == "uia":
            lines.append(f"  [{item.get('status')}] #{item.get('index')} "
                         f"{item.get('ref')} {item.get('type')} "
                         f"{item.get('name')[:80]}")
        else:
            lines.append(f"  [{item.get('status')}] {item.get('ref')} "
                         f"{item.get('text')[:100]}")
    return "\n".join(lines)[:_MAX_SUMMARY]


class ObservationDeltaCache:
    """有界会话级快照缓存，产出增量观察载荷（不含授权语义）。"""

    def __init__(self, *, max_keys: int = _MAX_KEYS):
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._state: dict[tuple, dict] = {}

    def reset(self) -> None:
        with self._lock:
            self._state.clear()

    def invalidate(self, source: str = "", target: str = "") -> None:
        with self._lock:
            for key in list(self._state):
                if (not source or key[0] == source) and (not target or key[1] == target):
                    self._state.pop(key, None)

    def update(self, source: str, raw, *, target: str = "") -> dict | None:
        if not isinstance(raw, dict) or not raw.get("ok") or source not in ("uia", "ocr"):
            return None
        items = _norm_uia(raw.get("elements")) if source == "uia" else _norm_ocr(raw.get("lines"))
        after = _assign_refs(source, items)
        key = (source, str(target or ""))
        with self._lock:
            state = self._state.get(key)
            if state is None:
                if len(self._state) >= self._max_keys:
                    self._state.pop(next(iter(self._state)))
                state = {"baseline_frame_id": "b_" + uuid.uuid4().hex[:12], "refs": {}}
                self._state[key] = state
            before = state["refs"]
            mode = "baseline" if not before else "delta"
            changed, refs, unchanged = _diff(
                before, after, baseline=(mode == "baseline"))
            state["refs"] = after
            bfid = state["baseline_frame_id"]
        payload = {
            "ok": True,
            "source": source,
            "target": str(target or ""),
            "mode": mode,
            "baseline_frame_id": bfid,
            "delta_id": "d_" + uuid.uuid4().hex[:12],
            "total": len(after),
            "unchanged": unchanged,
            "items": changed[:_MAX_ITEMS],
            "refs": dict(list(refs.items())[:_MAX_REFS]),
            "summary": _summary(source, mode, changed, unchanged, len(after)),
            "authorization_effect": "none",
            "terminal_effect": "none",
        }
        return payload

    def snapshot(self, source: str, target: str = "") -> dict:
        with self._lock:
            state = self._state.get((source, str(target or "")))
            if state is None:
                return {"cached": False, "count": 0}
            return {"cached": True, "baseline_frame_id": state["baseline_frame_id"],
                    "count": len(state["refs"]),
                    "refs": dict(list(state["refs"].items())[:_MAX_REFS])}


def compact_delta_text(payload: dict) -> str:
    """给模型的最小文本：摘要 + 稳定引用映射，仅包含变化项。"""
    if not isinstance(payload, dict):
        return ""
    parts = [str(payload.get("summary", ""))[:_MAX_SUMMARY]]
    refs = payload.get("refs") or {}
    if isinstance(refs, dict) and refs:
        parts.append("stable_refs=" + json.dumps(
            dict(list(refs.items())[:_MAX_REFS]), ensure_ascii=False, default=str)[:800])
    return "\n".join(parts)[:_MAX_SUMMARY + 900]


__all__ = ["ObservationDeltaCache", "compact_delta_text", "stable_ref"]
