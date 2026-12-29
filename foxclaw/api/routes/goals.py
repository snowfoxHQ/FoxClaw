"""跨天目标状态机 HTTP 入口（FOXCLAW_PROACTIVE=1 时有实例）。"""

from fastapi import HTTPException
from pydantic import BaseModel

from .. import app
from ...core import goals


def _store():
    store = goals.get_active()
    if store is None:
        raise HTTPException(503, "跨天目标未启用")
    return store


class GoalIn(BaseModel):
    title: str
    description: str = ""
    steps: list[str] = []
    budget: dict | None = None
    due_date: str = ""
    target: str = "owner"


class ProgressIn(BaseModel):
    step_index: int | None = None
    evidence: str = ""


class ReasonIn(BaseModel):
    reason: str = ""


class ExtendIn(BaseModel):
    max_runs: int | None = None
    max_actions: int | None = None
    max_days: int | None = None
    due_date: str | None = None


@app.get("/api/goals")
async def list_goals(status: str | None = None):
    store = _store()
    return {"goals": store.list(status), "plan": store.daily_plan(),
            "status": store.status()}


@app.post("/api/goals")
async def create_goal(body: GoalIn):
    try:
        return _store().create(
            body.title, steps=body.steps, budget=body.budget,
            due_date=body.due_date, description=body.description,
            target=body.target)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/goals/{goal_id}/progress")
async def goal_progress(goal_id: str, body: ProgressIn):
    return _store().record_progress(goal_id, body.step_index, body.evidence)


@app.post("/api/goals/{goal_id}/pause")
async def goal_pause(goal_id: str, body: ReasonIn):
    return _store().pause(goal_id, body.reason)


@app.post("/api/goals/{goal_id}/resume")
async def goal_resume(goal_id: str):
    return _store().resume(goal_id)


@app.post("/api/goals/{goal_id}/extend")
async def goal_extend(goal_id: str, body: ExtendIn):
    return _store().extend_budget(
        goal_id, max_runs=body.max_runs, max_actions=body.max_actions,
        max_days=body.max_days, due_date=body.due_date)


@app.post("/api/goals/{goal_id}/abandon")
async def goal_abandon(goal_id: str, body: ReasonIn):
    return _store().abandon(goal_id, body.reason)
