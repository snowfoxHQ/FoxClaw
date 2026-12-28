"""主动协助 HTTP 入口：观察判断、建议反馈、偏好规则与证据图。"""

import asyncio

from fastapi import HTTPException
from pydantic import BaseModel

from .. import app
from ...core import proactive_assist as assist


def _store():
    store = assist.get_active()
    if store is None:
        raise HTTPException(503, "主动协助未启用")
    return store


class ObserveIn(BaseModel):
    observation: str = ""
    user_intent: str = ""
    need_support: bool | None = None
    detail: str = ""
    invite: str = ""


class FeedbackIn(BaseModel):
    action: str


class MissedIn(BaseModel):
    observation: str
    reason: str = "user_asked_after_silence"


class RuleIn(BaseModel):
    text: str
    evidence: list[str] = []


class PropositionIn(BaseModel):
    claim: str
    evidence: list[str] = []


class EditIn(BaseModel):
    text: str = ""
    claim: str = ""
    reason: str = ""


class ReflectIn(BaseModel):
    proposals: list[dict] = []


class ResetIn(BaseModel):
    what: str = "all"


@app.get("/api/assist")
async def assist_status():
    s = _store()
    s.expire_unopened()
    return {
        "status": s.status(),
        "rules": s.list_rules(),
        "propositions": s.list_propositions(),
        "observations": s.recent_observations(20),
        "suggestions": s.list_suggestions(20),
    }


@app.post("/api/assist/observe")
async def assist_observe(body: ObserveIn):
    ctx = {"observation": body.observation, "user_intent": body.user_intent}
    if body.need_support is not None:
        ctx["need_support"] = body.need_support
    s = _store()
    if s.observer.judge is not None:
        return await asyncio.to_thread(
            s.observe_and_maybe_suggest, ctx,
            detail=body.detail, invite=body.invite)
    return s.observe_and_maybe_suggest(
        ctx, detail=body.detail, invite=body.invite)


@app.post("/api/assist/expire")
async def assist_expire():
    return {"expired": _store().expire_unopened()}


@app.post("/api/assist/suggestions/{sid}/feedback")
async def assist_feedback(sid: str, body: FeedbackIn):
    res = _store().feedback(sid, body.action)
    if not res.get("ok"):
        raise HTTPException(404 if res.get("code") in ("unknown_suggestion",) else 400,
                            res.get("code", "failed"))
    return res


@app.post("/api/assist/missed")
async def assist_missed(body: MissedIn):
    return _store().record_missed_opportunity(body.observation, reason=body.reason)


@app.get("/api/assist/propositions/{pid}/evidence")
async def assist_evidence(pid: str):
    return {"evidence": _store().proposition_evidence(pid)}


@app.post("/api/assist/propositions")
async def assist_propose(body: PropositionIn):
    res = _store().propose(body.claim, body.evidence)
    if not res.get("ok"):
        code = res.get("code")
        raise HTTPException(404 if code == "no_valid_evidence" else 400, code or "failed")
    return res


@app.patch("/api/assist/propositions/{pid}")
async def assist_edit_prop(pid: str, body: EditIn):
    res = _store().edit_proposition(pid, body.claim, body.reason)
    if not res.get("ok"):
        raise HTTPException(400, res.get("code", "failed"))
    return res


@app.delete("/api/assist/propositions/{pid}")
async def assist_delete_prop(pid: str, reason: str = ""):
    res = _store().delete_proposition(pid, reason)
    if not res.get("ok"):
        raise HTTPException(404, res.get("code", "failed"))
    return res


@app.post("/api/assist/rules")
async def assist_add_rule(body: RuleIn):
    res = _store().add_rule(body.text, evidence=body.evidence)
    if not res.get("ok"):
        raise HTTPException(400, res.get("code", "failed"))
    return res


@app.get("/api/assist/rules/{rid}/evidence")
async def assist_rule_evidence(rid: str):
    return {"evidence": _store().rule_evidence(rid)}


@app.patch("/api/assist/rules/{rid}")
async def assist_edit_rule(rid: str, body: EditIn):
    res = _store().edit_rule(rid, body.text)
    if not res.get("ok"):
        raise HTTPException(400, res.get("code", "failed"))
    return res


@app.delete("/api/assist/rules/{rid}")
async def assist_remove_rule(rid: str):
    res = _store().remove_rule(rid)
    if not res.get("ok"):
        raise HTTPException(404, res.get("code", "failed"))
    return res


@app.post("/api/assist/reflect")
async def assist_reflect(body: ReflectIn):
    s = _store()
    if body.proposals:
        return s.revise_rules(body.proposals)
    if s.reflector is None:
        return {"ok": True, "changed": 0, "reason": "no_proposals"}
    return await asyncio.to_thread(s.apply_reflection)


@app.post("/api/assist/reset")
async def assist_reset(body: ResetIn):
    res = _store().reset(body.what)
    if not res.get("ok"):
        raise HTTPException(400, res.get("code", "failed"))
    return res
