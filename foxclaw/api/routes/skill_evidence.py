"""技能验证存证与退役入口。"""

from fastapi import HTTPException
from pydantic import BaseModel

import foxclaw.api as _api

from .. import app
from ...skills.validation import get_active


def _ledger():
    ledger = get_active()
    if ledger is None:
        raise HTTPException(503, "技能验证存证未启用")
    return ledger


class RetireIn(BaseModel):
    reason: str = ""


@app.get("/api/ahs/skill-evidence")
async def skill_evidence(skill_id: str | None = None):
    ledger = _ledger()
    return {"status": ledger.status(), "records": ledger.list(skill_id)}


@app.post("/api/ahs/skill-evidence/{skill_id}/retire")
async def retire_skill(skill_id: str, body: RetireIn):
    ledger = _ledger()
    has_record = bool(ledger.list(skill_id))
    inst = None
    try:
        inst = _api.os_instance()
    except HTTPException:
        inst = None
    registered = bool(inst is not None
                      and getattr(inst, "md_skills", None) is not None
                      and inst.md_skills.get(skill_id) is not None)
    if not has_record and not registered:
        raise HTTPException(404, "技能不存在")
    rec = ledger.retire(skill_id, body.reason)
    try:
        if inst is not None and getattr(inst, "md_skills", None) is not None \
                and inst.md_skills.unregister(skill_id):
            inst.md_store.save(inst.md_skills)
    except HTTPException:
        pass
    return {"ok": True, "record": rec}
