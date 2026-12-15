"""双轨桌面操控入口：有 CUA 模型走模型链路，没有就原样走标准链路。

- 标准链路：调用方给出 (fallback_action, fallback_args)，经 desktop_act 安全边界执行。
- CUA 链路：engine.active() 且门控 ANSWER 时，由 Qwen-CUA 给候选视觉动作，
  每条候选动作**仍逐条经过同一个 desktop_act**（PolicyGate/nonce/通道守卫/双模路由），
  引擎不获得任何绕过授权的能力。
- 任一模型缺失、探针失败、门控 WAIT、候选为空、模型异常 → 无条件回退标准链路。

本模块不改变 desktop_act 本身的任何行为，因此不使用 CUA 时现有操控零变化。
"""
from __future__ import annotations


async def cua_act(desktop_act_fn, engine, fallback_action: str,
                  fallback_args: dict | None = None, *, frame_b64: str = "",
                  task_goal: str = "", history: list | None = None,
                  **act_kwargs) -> dict:
    """双轨执行。返回 dict 含 routed='cua'|'standard' 便于可观测。

    desktop_act_fn: 已装配的安全边界能力（与标准链路完全同一个函数）。
    engine: CuaEngine 或 None（None = 无模型，直接标准链路）。
    """
    fallback_args = fallback_args or {}
    routed = "standard"

    if engine is not None:
        try:
            active = engine.active()
        except Exception:
            active = False
        if active:
            try:
                proposal = engine.propose(frame_b64, task_goal, history)
            except Exception:
                proposal = None
            if proposal is not None and proposal.approved and proposal.actions:
                results = []
                for action, args in proposal.actions:
                    r = await desktop_act_fn(action, args, **act_kwargs)
                    if not isinstance(r, dict):
                        r = {"ok": True, "data": r}
                    results.append({"action": action, "result": r})
                    # 授权被拒/需确认/被守卫拦下：如实上抛，不擅自换动作重跑。
                    if (r.get("denied") or r.get("level") in ("deny", "confirm", "blocked")
                            or r.get("ok") is False):
                        return {"routed": "cua", "ok": False,
                                "source": proposal.source, "reason": proposal.reason,
                                "results": results}
                return {"routed": "cua", "ok": True, "source": proposal.source,
                        "reason": proposal.reason, "results": results}

    r = await desktop_act_fn(fallback_action, fallback_args, **act_kwargs)
    if not isinstance(r, dict):
        r = {"ok": True, "data": r}
    out = {"routed": routed, "ok": bool(r.get("ok", True)), "result": r}
    if engine is not None:
        out["cua_active"] = False
    return out
