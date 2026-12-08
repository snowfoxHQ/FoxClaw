"""断点续跑现场:当前中断任务 + 恢复过程事件。

只读端点,每次请求实时回放恢复日志,不追加任何事件。数据源:
  · `RestartRecovery.interrupted_snapshot()` —— 实时只读判定(替代启动期快照);
  · `RestartRecovery.steps_of(task_id)` —— 步骤级 checkpoint 回放;
  · `RestartRecovery.recent_events()/recent_write_failures()` —— 恢复过程与写失败诊断。

续跑方式:`POST /api/task`,原 task 文本 + `context={"_resume_task_id": "<task_id>"}`。
"""

import foxclaw.api as _api
from .. import app


@app.get("/api/recovery/status")
async def recovery_status():
    """实时中断清单 + checkpoint 步骤 + 恢复事件(只读,不触发重投)。"""
    os_ = _api.current_os()
    if os_ is None:
        return {"enabled": False, "source": "live_replay",
                "interrupted": [], "plan": {}, "events": [],
                "write_failures": [], "claims": []}
    rec = getattr(os_, "recovery", None)
    if rec is not None and hasattr(rec, "interrupted_snapshot"):
        interrupted = rec.interrupted_snapshot()
    else:
        interrupted = getattr(os_, "interrupted_tasks", []) or []
    out = []
    for t in interrupted:
        steps: list = []
        try:
            steps = rec.steps_of(t.task_id) if rec is not None else []
        except Exception:
            steps = []
        out.append({
            "task_id": t.task_id,
            "description": t.description,
            "session_id": t.session_id,
            "channel": t.channel,
            "status": t.status,
            "steps_count": len(steps),
            "last_steps": steps[-10:],
            "resume_hint": {"endpoint": "/api/task",
                            "context": {"_resume_task_id": t.task_id}},
        })
    try:
        plan = rec.plan_recovery(interrupted, emit=False) if rec is not None else None
    except TypeError:
        plan = getattr(os_, "recovery_plan", None)
    as_dict = getattr(plan, "to_dict", None)
    events = rec.recent_events(50) if rec is not None and hasattr(rec, "recent_events") else []
    failures = (rec.recent_write_failures(20) if rec is not None
                and hasattr(rec, "recent_write_failures") else [])
    claims = (rec.active_claims() if rec is not None
              and hasattr(rec, "active_claims") else [])
    return {"enabled": rec is not None, "source": "live_replay",
            "interrupted": out,
            "plan": as_dict() if callable(as_dict) else {},
            "events": events, "write_failures": failures,
            "claims": claims}
