"""HTTP 请求幂等：仅服务 /api/task 与 /api/ahs/run。

复用 core.IdempotencyGuard。调用方 key 定位同一记录，记录保存主体与参数指纹：
同 key 换主体/参数 → conflict；同 key 同参数 → 按记录状态 reuse，不自动重试。
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from ..core.idempotency import IdempotencyGuard, make_key
from .middleware import request_subject

_META = "_api_idempotency"

_UNCERTAIN_STATUSES = {
    "execution_uncertain", "execution_unknown", "executing",
    "pending_missing", "evidence_write_failed", "execution_state_unpersisted",
    "uncertain", "degraded", "unsupported",
}
_STATUS_FIELDS = {"status", "category", "state", "call_status"}


@dataclass
class _Decision:
    kind: str
    lookup_key: str = ""
    meta: dict[str, Any] | None = None
    body: dict[str, Any] | None = None
    status_code: int = 200


def request_key(endpoint: str, client_key: str) -> str:
    return make_key("api_request", endpoint, client_key)


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def _status_values(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _STATUS_FIELDS and isinstance(item, str):
                yield item.lower()
            else:
                yield from _status_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _status_values(item)


def _outcome(response: Any) -> str:
    if not isinstance(response, dict):
        return "success"
    statuses = set(_status_values(response))
    if statuses & _UNCERTAIN_STATUSES or response.get("uncertain") is True:
        return "uncertain"
    status = str(response.get("status", "")).lower()
    if (response.get("is_pending") is True or response.get("pending_confirmation")
            or status == "pending"):
        return "pending"
    if (response.get("success") is False or response.get("ok") is False
            or response.get("error")):
        return "failure"
    return "success"


def _body(status: str, outcome: str, reason: str = "") -> dict[str, Any]:
    item = {"status": status, "outcome": outcome}
    if reason:
        item["reason"] = reason
    return {"idempotency": item}


def _wrapped(response: Any, marker: str, outcome: str) -> dict[str, Any]:
    item = {"status": marker, "outcome": outcome}
    if isinstance(response, dict):
        body = dict(response)
        body["idempotency"] = item
        return body
    return {"result": response, "idempotency": item}


def _as_response(response: Any, status_code: int, marker: str, outcome: str):
    body = _wrapped(response, marker, outcome)
    if status_code == 200:
        return body
    return JSONResponse(body, status_code=status_code)


def prepare(
    guard: IdempotencyGuard,
    request: Any,
    endpoint: str,
    client_key: str,
    payload: dict[str, Any],
) -> _Decision:
    """原子占坑；返回 execute/reused/conflict/in_progress/bypass。"""
    key = (client_key or "").strip()
    if not key:
        return _Decision("bypass")

    subject = request_subject(request)
    target = str(payload.get("target", ""))
    fingerprint = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()[:20]
    domain = "api_" + endpoint.strip("/").replace("/", "_")
    full_key = make_key(domain, subject, endpoint, target, fingerprint)
    lookup_key = request_key(endpoint, key)
    meta = {
        "version": 1,
        "full_key": full_key,
        "state": "processing",
        "outcome": "in_progress",
        "response": None,
        "status_code": 200,
    }
    if guard.check_and_mark(lookup_key, {_META: meta}):
        return _Decision("execute", lookup_key=lookup_key, meta=meta)

    stored = guard.get_result(lookup_key) or {}
    stored_meta = stored.get(_META) if isinstance(stored, dict) else None
    if not isinstance(stored_meta, dict) or stored_meta.get("full_key") != full_key:
        return _Decision("conflict", status_code=409,
                         body=_body("conflict", "conflict",
                                    "同一幂等键的主体或参数与首次请求不一致"))
    if stored_meta.get("state") == "processing":
        return _Decision("in_progress", status_code=202,
                         body=_body("in_progress", "in_progress",
                                    "同一请求仍在执行，未自动重试"))
    return _Decision("reused", lookup_key=lookup_key, meta=stored_meta,
                     status_code=int(stored_meta.get("status_code", 200)))


def finish(guard: IdempotencyGuard, decision: _Decision,
           response: Any, outcome: str, status_code: int) -> None:
    meta = dict(decision.meta or {})
    meta.update(state="completed", outcome=outcome,
                response=copy.deepcopy(response), status_code=status_code)
    guard.update_result(decision.lookup_key, {_META: meta})


async def run(
    *,
    guard: IdempotencyGuard,
    request: Any,
    endpoint: str,
    client_key: str,
    payload: dict[str, Any],
    executor: Callable[[], Awaitable[tuple[Any, int]]],
):
    """执行或复用已记录结果；失败/不确定均原样记账，不转换为重试。"""
    decision = prepare(guard, request, endpoint, client_key, payload)
    if decision.kind == "bypass":
        response, status_code = await executor()
        return response if status_code == 200 else JSONResponse(response, status_code=status_code)
    if decision.kind in {"conflict", "in_progress"}:
        return JSONResponse(decision.body, status_code=decision.status_code)
    if decision.kind == "reused":
        return _as_response(copy.deepcopy(decision.meta.get("response")),
                            decision.status_code, "reused",
                            str(decision.meta.get("outcome", "success")))

    try:
        response, status_code = await executor()
    except HTTPException as exc:
        response = {"error": exc.detail, "detail": exc.detail}
        status_code, outcome = exc.status_code, "failure"
        finish(guard, decision, response, outcome, status_code)
        return JSONResponse(_wrapped(response, "created", outcome), status_code=status_code)
    except BaseException as exc:
        if not isinstance(exc, Exception):
            # 取消/中断必须落记账，避免 processing 永久卡死。
            try:
                finish(guard, decision, {"error": "cancelled"}, "uncertain", 499)
            except Exception:
                pass
            raise
        response = {"error": f"{type(exc).__name__}: {exc}"}
        status_code, outcome = 500, "failure"
        finish(guard, decision, response, outcome, status_code)
        return JSONResponse(_wrapped(response, "created", outcome), status_code=status_code)

    outcome = _outcome(response)
    finish(guard, decision, response, outcome, status_code)
    return _as_response(response, status_code, "created", outcome)
