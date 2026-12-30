"""Claim 验证标记判断：KEE 状态机与去重共用同一套显式验证语义。"""
from __future__ import annotations

_VERIFIED_STATUSES = ("verified", "pass", "passed", "ok")
_UNVERIFIED_STATUSES = ("unverified", "pending", "execution_only", "not_verified")


def _verification_extra(claim) -> dict:
    extra = getattr(claim, "extra", None) or {}
    ver = extra.get("verification")
    return ver if isinstance(ver, dict) else {}


def claim_is_verified(claim) -> bool:
    ver = _verification_extra(claim)
    if not ver:
        return False
    if ver.get("verified") is True:
        return True
    return str(ver.get("status", "")).lower() in _VERIFIED_STATUSES


def claim_is_unverified(claim) -> bool:
    ver = _verification_extra(claim)
    if not ver:
        return False
    if ver.get("verified") is False:
        return True
    return str(ver.get("status", "")).lower() in _UNVERIFIED_STATUSES
