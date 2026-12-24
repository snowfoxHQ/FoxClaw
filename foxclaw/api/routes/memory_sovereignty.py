"""记忆主权 HTTP 入口（FOXCLAW_PROACTIVE=1 时有实例）。"""

from fastapi import HTTPException
from pydantic import BaseModel

from .. import app
from ...core import memory_sovereignty as ms


def _store():
    store = ms.get_active()
    if store is None:
        raise HTTPException(503, "记忆主权层未启用")
    return store


class FactIn(BaseModel):
    content: str
    reason: str = ""


@app.get("/api/memory/profile")
async def profile_status(status: str = "active"):
    store = _store()
    return {"facts": store.list_facts(status), "episodes": store.episodes(20),
            "semantic": store._state["semantic"],
            "last_dream": store._state["last_dream"]}


@app.patch("/api/memory/profile/{fact_id}")
async def edit_profile_fact(fact_id: str, body: FactIn):
    return _store().edit_fact(fact_id, body.content, body.reason)


@app.delete("/api/memory/profile/{fact_id}")
async def delete_profile_fact(fact_id: str, reason: str = ""):
    return _store().delete_fact(fact_id, reason)


@app.post("/api/memory/dream")
async def run_dream():
    return _store().dream()
