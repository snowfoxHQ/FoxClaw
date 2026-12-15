"""闭源 CUA API 调用的审计留痕：写进既有 GovernanceAuditor 哈希链。

每次调用记录 backend / region / version / screenshot_hash / response_hash，
回放时能回答「这一步的决策来自哪个模型、数据发往哪里」。
"""
from __future__ import annotations

import hashlib


def _hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def record_cua_call(auditor, backend_meta, screenshot_b64: str = "",
                    response: str = "", decision_id: str = "") -> str:
    """写一条 layer=cua / action=cua_api_call 审计；auditor 为空时返回空串（不阻断执行）。"""
    if auditor is None:
        return ""
    detail = {
        "backend": getattr(backend_meta, "name", ""),
        "endpoint": getattr(backend_meta, "endpoint", ""),
        "region": getattr(backend_meta, "region", ""),
        "local": bool(getattr(backend_meta, "local", True)),
        "version": getattr(backend_meta, "version", ""),
        "screenshot_hash": _hash(screenshot_b64),
        "response_hash": _hash(response),
    }
    try:
        return auditor.record(
            layer="cua", actor="cua_backend", action="cua_api_call",
            verdict="allow", reason="闭源 CUA API 调用留痕", detail=detail,
            decision_id=decision_id or None)
    except Exception:
        # 审计失败不阻断授权后的执行（与既有 auditor 语义一致：记录失败绝不影响裁决）。
        return ""
