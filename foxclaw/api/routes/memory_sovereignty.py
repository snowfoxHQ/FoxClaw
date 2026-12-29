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


class EpisodeIn(BaseModel):
    content: str
    source: str = "user"
    session: str = ""
    agent_id: str = ""
    tags: list[str] = []


class DistillIn(BaseModel):
    content: str
    episode_id: str = ""
    source_tag: str | None = None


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


@app.post("/api/memory/episodes")
async def add_episode(body: EpisodeIn):
    store = _store()
    try:
        return store.append_episode(
            body.content, source=body.source, agent_id=body.agent_id,
            session=body.session, tags=body.tags)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/memory/facts")
async def add_fact(body: DistillIn):
    return _store().distill_fact(
        body.content, episode_id=body.episode_id, source_tag=body.source_tag)


@app.post("/api/memory/dream")
async def run_dream():
    return _store().dream()
