"""双轨桌面操控入口：无 CUA 模型走标准链路，有模型走「候选动作 + 两阶段确认」链路。

硬约束：用户确认 A 只能执行 A。CUA 候选动作与调用方的 fallback 动作不同，
不能复用 fallback 的 confirm_nonce（那会 action_mismatch 导致候选永远执行不了）。
改为两阶段：
  阶段一 propose → 逐条过同一个 desktop_act(confirmed=False) 取得「绑定该候选
    action+args」的 nonce，作为 pending_actions 返回（写动作不执行）；
  阶段二回传 pending_actions → 逐条用各自 nonce 过同一个 desktop_act 重放执行，
    跳过 propose，避免模型非确定性导致确认的动作与实际动作不一致。
引擎只产出候选，不获得绕过 PolicyGate/nonce/通道守卫/双模路由/审计的能力。
"""
from __future__ import annotations

import inspect


def _context_kwargs(act_kwargs: dict) -> dict:
    """剥离调用方的确认状态（属于 fallback 动作），保留会话/污点等上下文。"""
    return {k: v for k, v in act_kwargs.items()
            if k not in ("confirmed", "confirm_nonce")}


def _propose(engine, frame_b64: str, task_goal: str, history, risk_hint: str,
             backend: str):
    try:
        params = inspect.signature(engine.propose).parameters
        has_var_kw = any(p.kind == p.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params, has_var_kw = {}, False
    kwargs = {}
    if risk_hint and ("risk_hint" in params or has_var_kw):
        kwargs["risk_hint"] = risk_hint
    if backend and ("backend" in params or has_var_kw):
        kwargs["backend"] = backend
    if kwargs:
        return engine.propose(frame_b64, task_goal, history, **kwargs)
    return engine.propose(frame_b64, task_goal, history)


async def cua_act(desktop_act_fn, engine, fallback_action: str,
                  fallback_args: dict | None = None, *, frame_b64: str = "",
                  task_goal: str = "", history: list | None = None,
                  pending_actions: list | None = None,
                  risk_hint: str = "", backend: str = "",
                  **act_kwargs) -> dict:
    """双轨执行，返回 routed='cua'|'standard' 与 status 便于可观测。

    desktop_act_fn: 已装配的安全边界能力（与标准链路完全同一个函数）。
    engine: CuaEngine 或 None（None = 无模型，直接标准链路）。
    pending_actions: 阶段一回传的候选确认清单 [{action,args,confirm_nonce,...}]；
      提供即进入阶段二重放，不再调用 propose。
    """
    fallback_args = fallback_args or {}
    context = _context_kwargs(act_kwargs)

    # ── 阶段二：用每条候选自身的 nonce 重放（确认与动作严格一一绑定）──
    if pending_actions:
        results = []
        dry = False
        for item in pending_actions:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action", "")).strip()
            args = item.get("args") or {}
            if not isinstance(args, dict):
                args = {}
            nonce = str(item.get("confirm_nonce", "") or "")
            r = await desktop_act_fn(action, args, confirmed=True,
                                     confirm_nonce=nonce, **context)
            if not isinstance(r, dict):
                r = {"ok": True, "data": r}
            dry = dry or bool(r.get("dry_run")) or r.get("executed") is False
            results.append({"action": action, "result": r})
            if (r.get("denied") or r.get("level") in ("deny", "confirm", "blocked")
                    or r.get("ok") is False):
                return {"routed": "cua", "ok": False, "status": "replay_stopped",
                        "reason": "候选动作确认未通过或执行失败", "results": results}
        return {"routed": "cua", "ok": True,
                "status": "dry_run" if dry else "executed", "results": results}

    # ── 阶段一 / 标准链路 ──
    if engine is not None:
        try:
            active = engine.active()
        except Exception:
            active = False
        if active:
            try:
                proposal = _propose(engine, frame_b64, task_goal, history,
                                    risk_hint, backend)
            except Exception:
                proposal = None
            if proposal is not None and proposal.approved and proposal.actions:
                pending, results = [], []
                dry = False
                hitl = bool(getattr(proposal, "force_hitl", False))
                for action, args in proposal.actions:
                    # 强制未确认：候选的 nonce 必须由候选动作自己签发
                    ctx = dict(context)
                    ctx["confirmed"] = False
                    ctx["confirm_nonce"] = ""
                    if hitl:
                        ctx["require_confirm"] = True
                    r = await desktop_act_fn(action, args, **ctx)
                    if not isinstance(r, dict):
                        r = {"ok": True, "data": r}
                    if r.get("confirm_nonce"):
                        pending.append({
                            "action": action, "args": args,
                            "confirm_nonce": r["confirm_nonce"],
                            "confirm_expires_at": r.get("confirm_expires_at"),
                            "decision_id": r.get("decision_id"),
                        })
                        continue
                    if (r.get("denied") or r.get("level") in ("deny", "blocked")
                            or r.get("ok") is False):
                        return {"routed": "cua", "ok": False,
                                "status": "propose_blocked",
                                "source": proposal.source, "reason": proposal.reason,
                                "results": results + [{"action": action, "result": r}]}
                    dry = dry or bool(r.get("dry_run")) or r.get("executed") is False
                    results.append({"action": action, "result": r})
                if pending:
                    return {"routed": "cua", "ok": False,
                            "status": "confirm_required", "source": proposal.source,
                            "reason": proposal.reason,
                            "confirm_nonce": pending[0]["confirm_nonce"],
                            "pending_actions": pending, "executed": results}
                return {"routed": "cua", "ok": True,
                        "status": "dry_run" if dry else "executed",
                        "source": proposal.source, "reason": proposal.reason,
                        "results": results}

    # ── 无模型 / 未激活 / WAIT / 空候选 / 异常 → 标准链路（行为逐字不变）──
    r = await desktop_act_fn(fallback_action, fallback_args, **act_kwargs)
    if not isinstance(r, dict):
        r = {"ok": True, "data": r}
    out = {"routed": "standard", "ok": bool(r.get("ok", True)), "result": r}
    if engine is not None:
        out["cua_active"] = False
    return out
