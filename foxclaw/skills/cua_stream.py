"""流式规划器命令执行循环：逐条归一化命令经同一个 desktop_act 安全边界。

硬约束：模型只产候选命令；确认暂停后续行；拒绝/过期/取消立即停；不重试、不换动作。
"""
from __future__ import annotations

import asyncio

from ..desktop.cua_commands import ParsedCommand
from ..desktop.cua_wait import normalize_condition as _normalize_wait_condition
from .cua_act import _context_kwargs


def _cancelled(cancel_check) -> bool:
    if cancel_check is None:
        return False
    try:
        return bool(cancel_check())
    except Exception:
        return True


def _stale(decider, plan_frame_id: str, current_frame_id_fn) -> tuple[bool, str]:
    try:
        current = str(current_frame_id_fn() or "")
    except Exception:
        return True, ""
    if decider is not None:
        return decider.plan_stale(str(plan_frame_id or ""), current) != "fresh", current
    if not plan_frame_id or not current or str(plan_frame_id) != current:
        return True, current
    return False, current


async def cua_stream_act(desktop_act_fn, commands, *, plan_frame_id: str = "",
                         current_frame_id_fn=None, decider=None,
                         cancel_check=None, task_context=None,
                         validator=None, takeover=None, wait_fn=None,
                         **act_kwargs) -> dict:
    """按行执行规划器命令。commands 为 ParsedCommand 可迭代对象。"""
    context = _context_kwargs(act_kwargs)
    if cancel_check is None and takeover is not None:
        try:
            cancel_check = takeover.is_cancelled
        except Exception:
            cancel_check = None
    results: list[dict] = []
    trace: list[dict] = []
    dry_run_seen = False
    executed_any = False
    for cmd in commands:
        if _cancelled(cancel_check):
            trace.append({"event": "cancelled"})
            return {"ok": False, "status": "cancelled", "reason": "用户接管/急停取消",
                    "results": results, "trace": trace}
        if not isinstance(cmd, ParsedCommand) or cmd.kind == "invalid" or not cmd.ok:
            err = getattr(cmd, "error", "") or "命令格式无效"
            raw = getattr(cmd, "raw", "") or ""
            trace.append({"event": "invalid_command", "raw": raw[:200], "error": err,
                          "line_no": getattr(cmd, "line_no", 0)})
            return {"ok": False, "status": "rejected_command", "reason": err,
                    "results": results, "trace": trace}
        if cmd.kind == "ask":
            trace.append({"event": "ask", "question": cmd.args.get("question", "")})
            return {"ok": True, "status": "ask",
                    "question": cmd.args.get("question", ""),
                    "results": results, "trace": trace}
        if cmd.kind == "done":
            trace.append({"event": "done_candidate"})
            if task_context is not None:
                try:
                    task_context.set_candidate_terminal("done")
                except Exception:
                    pass
            return {"ok": True, "status": "done_candidate",
                    "candidate_terminal": "done", "results": results, "trace": trace}
        if cmd.kind == "wait":
            trace.append({"event": "wait"})
            results.append({"action": "wait", "args": {},
                            "result": {"ok": True, "status": "wait"}})
            continue
        if cmd.kind == "wait_until":
            if wait_fn is None:
                trace.append({"event": "wait_unavailable"})
                return {"ok": False, "status": "wait_unavailable",
                        "reason": "只读条件等待未装配，已停止",
                        "results": results, "trace": trace}
            cond, cond_err = _normalize_wait_condition(cmd.args.get("condition"))
            if cond_err:
                trace.append({"event": "invalid_wait_condition", "reason": cond_err})
                return {"ok": False, "status": "rejected_command",
                        "reason": cond_err, "results": results, "trace": trace}
            try:
                wres = await asyncio.to_thread(
                    wait_fn, cond, cancel_check=cancel_check)
                if hasattr(wres, "__await__"):
                    wres = await wres
            except Exception as e:
                wres = {"ok": False, "status": "wait_error",
                        "reason": type(e).__name__}
            if not isinstance(wres, dict):
                wres = {"ok": False, "status": "wait_error", "reason": "等待结果无效"}
            if wres.get("status") == "cancelled" or _cancelled(cancel_check):
                trace.append({"event": "cancelled", "during": "wait_until"})
                return {"ok": False, "status": "cancelled",
                        "reason": "用户接管/急停取消",
                        "results": results, "trace": trace}
            if not wres.get("ok"):
                trace.append({"event": "wait_failed", "status": wres.get("status")})
                return {"ok": False, "status": wres.get("status") or "wait_failed",
                        "reason": wres.get("reason") or "条件等待未满足，已停止",
                        "results": results, "trace": trace}
            trace.append({"event": "wait_matched", "polls": wres.get("polls", 0)})
            results.append({"action": "wait_until", "args": {"condition": cond},
                            "result": {"ok": True, "status": "matched",
                                       "polls": wres.get("polls", 0),
                                       "wrapped": str(wres.get("wrapped", ""))[:400]}})
            continue
        if cmd.kind != "action" or not cmd.action:
            trace.append({"event": "invalid_command", "raw": cmd.raw[:200],
                          "error": "未知命令类型"})
            return {"ok": False, "status": "rejected_command",
                    "reason": "未知命令类型", "results": results, "trace": trace}

        if current_frame_id_fn is not None:
            stale, current = _stale(decider, plan_frame_id, current_frame_id_fn)
            if stale:
                trace.append({"event": "plan_stale", "plan_frame_id": plan_frame_id,
                              "current_frame_id": current,
                              "line_no": cmd.line_no, "raw": cmd.raw[:200]})
                return {"ok": False, "status": "plan_stale",
                        "reason": "画面/计划版本已变化，丢弃未执行命令",
                        "plan_frame_id": plan_frame_id,
                        "current_frame_id": current,
                        "results": results, "trace": trace}
        if _cancelled(cancel_check):
            trace.append({"event": "cancelled"})
            return {"ok": False, "status": "cancelled", "reason": "用户接管/急停取消",
                    "results": results, "trace": trace}

        if validator is not None:
            try:
                vres = await asyncio.to_thread(
                    validator.validate, cmd.action, cmd.args)
                if hasattr(vres, "__await__"):
                    vres = await vres
            except Exception as e:
                vres = {"ok": False, "reason": f"校验异常: {type(e).__name__}"}
            if not isinstance(vres, dict) or not vres.get("ok"):
                reason = vres.get("reason", "校验失败") if isinstance(vres, dict) else "校验失败"
                trace.append({"event": "validation_failed", "action": cmd.action,
                              "reason": reason, "line_no": cmd.line_no})
                return {"ok": False, "status": "validation_failed",
                        "reason": reason, "results": results, "trace": trace}

        risk = "unknown"
        require_confirm = False
        if decider is not None:
            try:
                risk = decider.assess_risk(cmd.raw or cmd.action)
            except Exception:
                risk = "high"
            require_confirm = risk == "high"
            trace.append({"event": "risk", "value": risk, "line_no": cmd.line_no})
        kwargs = dict(context)
        kwargs["confirmed"] = False
        kwargs["confirm_nonce"] = ""
        if require_confirm:
            kwargs["require_confirm"] = True
        try:
            r = await desktop_act_fn(cmd.action, cmd.args, **kwargs)
        except Exception as e:
            trace.append({"event": "execution_error", "error": type(e).__name__})
            return {"ok": False, "status": "execution_error",
                    "reason": f"执行边界异常: {type(e).__name__}",
                    "results": results, "trace": trace}
        if not isinstance(r, dict):
            r = {"ok": True, "data": r}
        if r.get("confirm_nonce"):
            pending = [{
                "action": cmd.action, "args": cmd.args,
                "confirm_nonce": r["confirm_nonce"],
                "confirm_expires_at": r.get("confirm_expires_at"),
                "decision_id": r.get("decision_id"),
            }]
            trace.append({"event": "confirm_required", "action": cmd.action})
            return {"ok": False, "status": "confirm_required",
                    "reason": r.get("reason") or "高风险动作需确认",
                    "confirm_nonce": pending[0]["confirm_nonce"],
                    "pending_actions": pending, "results": results, "trace": trace}
        if (r.get("denied") or r.get("level") in ("deny", "blocked")
                or r.get("ok") is False):
            status = "blocked" if (r.get("denied") or r.get("level") in
                                   ("deny", "blocked")) else "execution_failed"
            trace.append({"event": status, "action": cmd.action,
                          "reason": r.get("reason") or r.get("error") or ""})
            return {"ok": False, "status": status,
                    "reason": r.get("reason") or r.get("error") or "动作未通过执行边界",
                    "results": results + [{"action": cmd.action, "args": cmd.args,
                                           "result": r}],
                    "trace": trace}
        results.append({"action": cmd.action, "args": cmd.args, "result": r})
        if r.get("dry_run") or r.get("executed") is False:
            dry_run_seen = True
            trace.append({"event": "dry_run", "action": cmd.action})
            continue
        executed_any = True
        trace.append({"event": "executed", "action": cmd.action})
        if validator is not None:
            try:
                await asyncio.to_thread(validator.observe_result,
                                        cmd.action, cmd.args, r)
            except Exception:
                pass
    return {"ok": True,
            "status": "dry_run" if (dry_run_seen and not executed_any) else "executed",
            "results": results, "trace": trace}
