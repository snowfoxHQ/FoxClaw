"""浏览器子系统(HIR-Browser)端点。

从 foxclaw/api.py 原样搬移(纯搬移,零行为变更)。共享 OS 实例经 `_api.current_os()`
晚绑定读取;路由用 `@app` 装饰器在 import 时注册。
"""

from pydantic import BaseModel

import foxclaw.api as _api
from .. import app


class BrowserActPayload(BaseModel):
    type: str
    target: str | None = None
    value: object | None = None
    meta: dict = {}
    confirmed: bool = False
    # 写动作确认:首次调用返回 confirm_nonce,确认后带 confirmed=true + 该 nonce 重发
    # (同动作、同参数、有效期内、只能用一次)。只带 confirmed=true 不带 nonce 一律按未确认处理。
    confirm_nonce: str = ""
    # 会话标识:确认码绑定到会话,防止一个会话的确认被另一会话复用。
    session: str = ""


@app.get("/api/browser/status")
async def browser_status():
    """浏览器子系统能力/会话状态(available/session_active/launch_error)。"""
    return _api.os_instance().browser_service.status()


@app.get("/api/browser/perceive")
async def browser_perceive():
    """只感知当前页面语义结构(带编号的可交互元素 + 摘要),不改变页面。
 :经统一感知准入边界(observe)——权限放行后才感知;结果带 wrapped/source/taint;
 未授权 fail-closed 拒绝,不再直接返回原始感知。"""
    r = await _api.os_instance().observe(source="browser", scope="page:*", sensitivity="private")
    if not r.allowed:
        return {"ok": False, "denied": True, "reason": r.reason,
                "decision_id": r.decision_id}
    # I4-01:wrapped 是唯一感知内容出口,raw 不进 API 响应。
    # 只显式透出系统生成的可信元数据;页面语义/提取内容等外部数据一律不返回。
    raw = r.raw if isinstance(r.raw, dict) else {}
    resp = {"ok": raw.get("ok", True), "wrapped": r.wrapped,
            "source": r.source, "taint": r.taint,
            "decision_id": r.decision_id}
    for key in ("available", "error"):
        if key in raw:
            resp[key] = raw[key]
    return resp


@app.post("/api/browser/act")
async def browser_act(p: BrowserActPayload):
    """执行一个 Web 动作,返回校验后最新语义结构。
 :先经操作意图授权边界(os.browser_act → check_action),deny/confirm fail-closed
 拒绝,不再直接执行;write 副作用动作需前端带 confirmed=true **和**首次调用返回的
 confirm_nonce 才放行(nonce 一次性、绑参数、5 分钟过期)。"""
    payload = p.model_dump()
    confirmed = payload.pop("confirmed", False)
    confirm_nonce = payload.pop("confirm_nonce", "")
    session = payload.pop("session", "")
    return await _api.os_instance().browser_act(p.type, payload, confirmed=confirmed,
                                                confirm_nonce=confirm_nonce,
                                                session=session)
