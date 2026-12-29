"""只读有界条件等待：把「等界面变化」收敛为一次模型往返，不执行任何写动作。

条件只基于 UIA 控件或 OCR 文本；超时/感知失败即停，不重试写动作、不替换动作，
结果文本按来源 wrap_untrusted 后再交给模型。
"""
from __future__ import annotations

import asyncio
import inspect
import time

from ..core.injection_guard import wrap_untrusted

_MAX_CONTAINS = 120
_MAX_TIMEOUT = 10.0
_MAX_INTERVAL = 1.0
_MAX_POLLS = 20
_MAX_TEXT = 1600


def normalize_condition(condition) -> tuple[dict | None, str]:
    """归一化并校验条件；只接受确定性的文本包含/元素匹配，不用正则。"""
    if not isinstance(condition, dict):
        return None, "条件必须是对象"
    kind = str(condition.get("kind", "") or "")
    source = str(condition.get("source", "both") or "both")
    if source not in ("uia", "ocr", "both"):
        return None, "条件来源无效"
    if kind in ("text", "absent"):
        needle = str(condition.get("contains", "") or "")
        if not needle or len(needle) > _MAX_CONTAINS or "\n" in needle or "\r" in needle:
            return None, "文本条件无效或过长"
        return {"kind": kind, "contains": needle, "source": source}, ""
    if kind == "element":
        name = str(condition.get("name", "") or "").strip()
        etype = str(condition.get("type", "") or "").strip()
        if not name and not etype:
            return None, "元素条件缺少名称或类型"
        if len(name) > _MAX_CONTAINS or len(etype) > 64:
            return None, "元素条件过长"
        return {"kind": kind, "name": name, "type": etype, "source": "uia"}, ""
    return None, "不支持的条件类型"


def _uia_text(raw: dict) -> str:
    parts = []
    for e in (raw.get("elements") or [])[:256]:
        if isinstance(e, dict):
            parts.append(str(e.get("name", "") or ""))
            parts.append(str(e.get("value", "") or ""))
    return "\n".join(parts)


def _ocr_text(raw: dict) -> str:
    return str(raw.get("text", "") or "")[:_MAX_TEXT]


def match_condition(condition: dict, *, uia: dict | None = None,
                    ocr: dict | None = None) -> dict | None:
    """匹配观察条件并返回含稳定控件引用的命中摘要；无副作用，未命中返回 None。"""
    from .state_delta import stable_ref

    kind = condition.get("kind")
    source = condition.get("source")
    ocr_txt = _ocr_text(ocr) if isinstance(ocr, dict) else ""
    uia_txt = _uia_text(uia) if isinstance(uia, dict) else ""
    combined = "\n".join(x for x in (ocr_txt, uia_txt) if x)
    if kind in ("text", "absent"):
        needle = condition["contains"]
        hay = {"uia": uia_txt, "ocr": ocr_txt, "both": combined}[source]
        found = needle in hay
        if (kind == "text" and found) or (kind == "absent" and not found):
            return {"matched": True, "source": source, "contains": needle,
                    "excerpt": hay[:200]}
        return None
    if kind == "element":
        for e in (uia or {}).get("elements") or []:
            if not isinstance(e, dict):
                continue
            name = str(e.get("name", "") or "")
            etype = str(e.get("type", "") or "")
            if condition["name"] and condition["name"] not in name:
                continue
            if condition["type"] and condition["type"].lower() != etype.lower():
                continue
            return {"matched": True, "source": "uia", "index": e.get("index"),
                    "name": name[:120], "type": etype[:64],
                    "ref": stable_ref("uia", e)}
    return None


async def wait_until(condition, *, perceive, timeout: float = 5.0,
                     interval: float = 0.25, max_polls: int = 20,
                     now_fn=None, sleep_fn=None,
                     cancel_check=None) -> dict:
    """有界只读轮询。perceive(source) 返回 UIA/OCR 原始 dict（同步或异步）。"""
    cond, err = normalize_condition(condition)
    if err:
        return {"ok": False, "status": "invalid_condition", "reason": err}
    bound_timeout = max(0.1, min(_MAX_TIMEOUT, float(timeout or 5.0)))
    bound_interval = max(0.05, min(_MAX_INTERVAL, float(interval or 0.25)))
    bound_polls = max(1, min(_MAX_POLLS, int(max_polls or 20)))
    now = now_fn or time.monotonic
    sleep = sleep_fn or asyncio.sleep
    start = float(now())
    polls = 0
    while polls < bound_polls:
        if cancel_check is not None and cancel_check():
            return {"ok": False, "status": "cancelled", "polls": polls,
                    "condition": cond}
        polls += 1
        raws = {}
        try:
            for src in ("uia", "ocr") if cond["source"] == "both" else (cond["source"],):
                res = perceive(src)
                if inspect.isawaitable(res):
                    res = await res
                if not isinstance(res, dict) or not res.get("ok"):
                    return {"ok": False, "status": "perceive_error",
                            "reason": f"{src} 感知不可用", "polls": polls,
                            "condition": cond}
                raws[src] = res
        except Exception:
            return {"ok": False, "status": "perceive_error",
                    "reason": "感知异常", "polls": polls, "condition": cond}
        hit = match_condition(cond, uia=raws.get("uia"), ocr=raws.get("ocr"))
        if hit is not None:
            wrapped = wrap_untrusted(str(hit.get("excerpt") or hit.get("name") or "")[:200],
                                     source=cond["source"])
            return {"ok": True, "status": "matched", "polls": polls,
                    "condition": cond, "matched": hit, "wrapped": wrapped,
                    "authorization_effect": "none", "terminal_effect": "none"}
        if float(now()) - start >= bound_timeout:
            break
        await sleep(bound_interval)
    return {"ok": False, "status": "timeout", "polls": polls,
            "condition": cond, "authorization_effect": "none",
            "terminal_effect": "none"}


__all__ = ["normalize_condition", "match_condition", "wait_until"]
