"""主动调度只读状态与确认入口（FOXCLAW_PROACTIVE=1 时有实例）。"""

from fastapi import HTTPException
from pydantic import BaseModel

from .. import app
from ...core import proactive


def _active():
    sched = proactive.get_active()
    if sched is None:
        raise HTTPException(503, "主动调度未启用")
    return sched


@app.get("/api/proactive")
async def proactive_status():
    return _active().status()


class ConfirmIn(BaseModel):
    confirm_nonce: str
    session: str = ""


@app.post("/api/proactive/confirm")
async def proactive_confirm(body: ConfirmIn):
    return _active().confirm_outbound(body.confirm_nonce, body.session)
