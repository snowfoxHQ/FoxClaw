"""桌面操控子系统端点（感知层 + 操作层）。"""
from pydantic import BaseModel

import foxclaw.api as _api
from ...skills.observation import screen_capture_request
from ...desktop.cua_runtime import parse_command_lines
from ...desktop.cua_live import LIVE_MAX_FRAMES, decode_live_audio
from .. import app


class DesktopActPayload(BaseModel):
    action: str
    args: dict = {}
    confirmed: bool = False
    # 写动作确认:首次调用返回 confirm_nonce,确认后带 confirmed=true + 该 nonce 重发
    # (同动作、同参数、有效期内、只能用一次)。只带 confirmed=true 不带 nonce 一律按未确认处理。
    confirm_nonce: str = ""
    # 会话标识:确认码绑定到会话,防止一个会话的确认被另一会话复用。
    session: str = ""
    # 可选运行模式 dry_run/background/drive/guide；留空保持既有行为。
    mode: str = ""


class CuaActPayload(DesktopActPayload):
    """双轨入口：action/args 是标准回退动作；有模型且门控通过时由 CUA 候选动作替换。"""
    mode: str = "dry_run"
    frame: str = ""
    # 观察流帧句柄：必须来自已放行观察租约的 FrameStore；裸 frame 不再直接送模型。
    frame_id: str = ""
    decision_id: str = ""
    task: str = ""
    # M5 风险提示与显式后端选择：显式后端只能落在已注册且允许的集合内。
    risk: str = ""
    backend: str = ""
    history: list = []
    # 阶段二：回传阶段一签发的候选确认清单，逐条用各自 nonce 重放，跳过 propose。
    pending_actions: list = []


@app.get("/api/desktop/status")
async def desktop_status():
    """桌面操控子系统能力状态（available/windows_supported）。"""
    return _api.os_instance().desktop_service.status()


@app.get("/api/desktop/screen")
async def desktop_screen(x: int | None = None, y: int | None = None,
                         width: int | None = None, height: int | None = None,
                         target: str = ""):
    """全屏 / 区域 / 窗口截图（感知通道）：经统一观察边界，未授权 fail-closed。"""
    region = None
    if any(v is not None for v in (x, y, width, height)):
        region = {"x": x, "y": y, "width": width, "height": height}
    scope, perceive_kwargs, err = screen_capture_request(region, target)
    if err:
        return {"ok": False, "error": err}
    r = await _api.os_instance().screen_capture(
        source="screen", scope=scope, sensitivity="sensitive",
        perceive_kwargs=perceive_kwargs)
    return _perceive_resp(r)


@app.get("/api/desktop/windows")
async def desktop_windows():
    """窗口列举（感知通道）。：经统一观察边界，未授权 fail-closed。"""
    r = await _api.os_instance().window_list(
        source="windows", scope="full", sensitivity="private")
    return _perceive_resp(r)


@app.get("/api/desktop/uitree")
async def desktop_uitree(delta: bool = False, target: str = ""):
    """UI Automation 元素树（感知通道）：经统一观察边界，未授权 fail-closed。

    delta=true 时返回相对上次观察的增量与稳定控件引用（仍只输出 wrapped）。
    """
    target = str(target or "").strip()
    r = await _api.os_instance().ui_tree(
        source="uia", scope=f"window:{target}" if target else "full",
        sensitivity="sensitive",
        perceive_kwargs={"target": target} if target else {},
        delta=delta, delta_target=target)
    return _perceive_resp(r)


@app.get("/api/desktop/ocr")
async def desktop_ocr(delta: bool = False):
    """屏幕 OCR（感知通道）：经统一观察边界，未授权 fail-closed。

    delta=true 时只返回相对上次观察变化的文字行与稳定引用。
    """
    r = await _api.os_instance().ocr(
        source="ocr", scope="full", sensitivity="sensitive", delta=delta)
    return _perceive_resp(r)


@app.post("/api/desktop/act")
async def desktop_act(p: DesktopActPayload):
    """执行一个桌面操作（键鼠/窗口/剪贴板/shell/文件）。

 action 形如 `mouse:click` / `shell:run` / `file:write`。：先经操作意图授权边界
 （os.desktop_act → check_action），deny/confirm fail-closed；write/副作用动作需前端带
 confirmed=true **和**首次调用返回的 confirm_nonce 才放行(nonce 一次性、绑参数、5 分钟过期)。
 shell:run / file:delete 默认 deny(FOXCLAW_DESKTOP_ACT_DENY 可覆盖)。
 """
    return await _api.os_instance().desktop_act(p.action, p.args, confirmed=p.confirmed,
                                                confirm_nonce=p.confirm_nonce,
                                                session=p.session, mode=p.mode)


@app.post("/api/desktop/cua")
async def desktop_cua_act(p: CuaActPayload):
    """双轨桌面操作。两个模型都配置且门控通过 → CUA 候选动作（仍逐条过安全边界）；
    否则回退 p.action/p.args 走与 /api/desktop/act 完全相同的标准链路。

    感知输入必须绑定已放行的观察流帧（frame_id 解析 FrameStore 并校验租约/
    decision_id）；调用方直传的裸 frame 一律拒绝，不送入模型后端。
    响应 routed='cua'|'standard' 标明走了哪条轨；未配置模型时零网络请求。
    """
    os_inst = _api.os_instance()
    frame_b64 = ""
    if p.frame_id:
        stream = getattr(os_inst, "frame_stream", None)
        rec = (stream.resolve_authorized_frame(p.frame_id, decision_id=p.decision_id)
               if stream is not None else None)
        if rec is None:
            return {"ok": False, "denied": True, "code": "frame_unbound",
                    "reason": "frame_id 未绑定有效观察授权或 decision_id 不匹配，已拒绝"}
        frame_b64 = rec.image_b64
    elif p.frame:
        return {"ok": False, "denied": True, "code": "frame_unbound",
                "reason": "裸 frame 未绑定观察授权，已拒绝；请使用观察流 frame_id 或走标准动作链路"}
    return await os_inst.cua_act(
        p.action, p.args, frame_b64=frame_b64, task_goal=p.task, history=p.history,
        pending_actions=p.pending_actions, risk_hint=p.risk, backend=p.backend,
        confirmed=p.confirmed, confirm_nonce=p.confirm_nonce, session=p.session,
        mode=p.mode)


class ObserveLeasePayload(BaseModel):
    scope: str = "full"
    ttl: float | None = None


class ObserveFramePayload(BaseModel):
    lease_id: str
    force: bool = False


class CuaStreamPayload(BaseModel):
    frame_id: str
    decision_id: str = ""
    lease_id: str = ""
    script: str = ""
    commands: list = []
    mode: str = "dry_run"
    session: str = ""


class CuaInstantPayload(BaseModel):
    text: str
    frame_id: str
    decision_id: str = ""
    mode: str = "dry_run"
    session: str = ""


class CuaPlanPayload(BaseModel):
    frame_id: str
    decision_id: str = ""
    task: str = ""
    frame_summary: str = ""
    history: list = []
    mode: str = "dry_run"
    session: str = ""


class CuaLivePayload(BaseModel):
    prompt: str = ""
    mode: str = "dry_run"
    session: str = ""
    # 麦克风 PCM（16kHz 单声道 16-bit，base64）与经观察租约授权的屏幕帧
    audio_pcm_b64: str = ""
    frame_ids: list = []
    decision_id: str = ""


class CuaTakeoverPayload(BaseModel):
    action: str = "status"
    reason: str = ""
    confirmed: bool = False
    mode: str = "drive"
    pinned: bool = False


def _cua_runtime(os_inst):
    return getattr(os_inst, "cua_runtime", None)


def _resolve_frame(os_inst, frame_id: str, decision_id: str = ""):
    stream = getattr(os_inst, "frame_stream", None)
    rec = (stream.resolve_authorized_frame(frame_id, decision_id=decision_id)
           if stream is not None else None)
    if rec is None:
        return None, {"ok": False, "denied": True, "code": "frame_unbound",
                      "reason": "frame_id 未绑定有效观察授权或 decision_id 不匹配，已拒绝"}
    return rec, None


@app.post("/api/desktop/observe/lease")
async def desktop_observe_lease(p: ObserveLeasePayload):
    """开启观察流租约：只返回授权元数据，不返回任何屏幕内容。"""
    stream = getattr(_api.os_instance(), "frame_stream", None)
    if stream is None:
        return {"ok": False, "denied": True, "code": "observe_unavailable"}
    return stream.open_lease(scope=p.scope, ttl=p.ttl)


@app.delete("/api/desktop/observe/lease")
async def desktop_observe_revoke(lease_id: str = ""):
    stream = getattr(_api.os_instance(), "frame_stream", None)
    if stream is None:
        return {"ok": False, "denied": True, "code": "observe_unavailable"}
    return {"ok": bool(stream.revoke_lease(lease_id)), "lease_id": lease_id}


@app.post("/api/desktop/observe/frame")
async def desktop_observe_frame(p: ObserveFramePayload):
    """按授权租约采集帧并产出变化门控事件；只返回公开元数据，不返回原始图像。"""
    rt = _cua_runtime(_api.os_instance())
    if rt is None:
        return {"ok": False, "denied": True, "code": "cua_runtime_unavailable"}
    return await rt.capture_frame(p.lease_id, force=p.force)


@app.post("/api/desktop/cua/stream")
async def desktop_cua_stream(p: CuaStreamPayload):
    """按已授权帧执行一行一条的候选命令；全部经同一 desktop_act 边界。"""
    os_inst = _api.os_instance()
    rec, err = _resolve_frame(os_inst, p.frame_id, p.decision_id)
    if err:
        return err
    rt = _cua_runtime(os_inst)
    if rt is None:
        return {"ok": False, "denied": True, "code": "cua_runtime_unavailable"}
    if p.lease_id and p.lease_id != rec.lease_id:
        return {"ok": False, "denied": True, "code": "lease_mismatch",
                "reason": "租约与帧不匹配，已拒绝"}
    cmds, parse_err = parse_command_lines(p.script, p.commands)
    if parse_err:
        return {"ok": False, "denied": True, "code": "invalid_commands",
                "reason": parse_err}
    current_fn = (lambda: rt.current_frame_id(p.lease_id)) if p.lease_id \
        else (lambda: rec.frame_id)
    return await rt.run_commands(cmds, plan_frame_id=rec.frame_id,
                                 current_frame_id_fn=current_fn,
                                 session=p.session, mode=p.mode)


@app.post("/api/desktop/cua/instant")
async def desktop_cua_instant(p: CuaInstantPayload):
    """本地即时指令：命中后仍经同一授权边界，未命中不猜测、不调用模型。"""
    os_inst = _api.os_instance()
    rec, err = _resolve_frame(os_inst, p.frame_id, p.decision_id)
    if err:
        return err
    rt = _cua_runtime(os_inst)
    if rt is None:
        return {"ok": False, "denied": True, "code": "cua_runtime_unavailable"}
    return await rt.run_instant(p.text, frame_id=rec.frame_id,
                                session=p.session, mode=p.mode)


@app.post("/api/desktop/cua/plan")
async def desktop_cua_plan(p: CuaPlanPayload):
    """可选流式规划器：只产候选命令，逐条经 desktop_act；未配置不调用模型。"""
    os_inst = _api.os_instance()
    rec, err = _resolve_frame(os_inst, p.frame_id, p.decision_id)
    if err:
        return err
    rt = _cua_runtime(os_inst)
    if rt is None:
        return {"ok": False, "denied": True, "code": "cua_runtime_unavailable"}
    return await rt.plan_and_run(frame_id=rec.frame_id, task_goal=p.task,
                                 frame_summary=p.frame_summary, history=p.history,
                                 session=p.session, mode=p.mode)


@app.post("/api/desktop/cua/live")
async def desktop_cua_live(p: CuaLivePayload):
    """可选 Live 实时预览：模型只产候选工具调用，逐条经同一 desktop_act（默认 dry_run）。"""
    os_inst = _api.os_instance()
    live = getattr(os_inst, "cua_live", None)
    if live is None or not live.active():
        return {"ok": False, "denied": True, "code": "live_unavailable",
                "reason": "Live 未启用或未配置实时模型/凭证"}
    live_mode = str(p.mode or "").strip() or "dry_run"
    if live_mode != "dry_run":
        return {"ok": False, "denied": True, "code": "live_mode_not_allowed",
                "reason": "Live 实时模型只允许 dry_run 候选模式（fail-closed）"}
    audio_pcm, audio_err = decode_live_audio(p.audio_pcm_b64)
    if audio_err:
        return {"ok": False, "denied": True, "code": "invalid_audio",
                "reason": audio_err}
    frame_ids = [str(f).strip() for f in (p.frame_ids or []) if str(f).strip()]
    frame_images: list[str] = []
    if frame_ids:
        if len(frame_ids) > LIVE_MAX_FRAMES:
            return {"ok": False, "denied": True, "code": "too_many_frames",
                    "reason": f"单次最多携带 {LIVE_MAX_FRAMES} 帧画面"}
        if not audio_pcm:
            return {"ok": False, "denied": True, "code": "invalid_input",
                    "reason": "发送屏幕画面需同时提供音频（实时协议要求先发送音频）"}
        stream = getattr(os_inst, "frame_stream", None)
        for fid in frame_ids:
            rec = (stream.resolve_authorized_frame(fid, decision_id=p.decision_id)
                   if stream is not None else None)
            if rec is None:
                return {"ok": False, "denied": True, "code": "frame_unbound",
                        "reason": "frame_ids 未绑定有效观察授权或 decision_id 不匹配，已拒绝"}
            frame_images.append(rec.image_b64)
    extra = {}
    if audio_pcm or frame_images:
        extra = {"audio_pcm": audio_pcm, "frame_images": frame_images}
    rt = _cua_runtime(os_inst)
    validator = getattr(rt, "validator", None)
    if validator is not None:
        extra["validator"] = validator
    allowed = getattr(rt, "allowed_commands", None)
    if allowed is not None:
        extra["allowed_commands"] = allowed
    return await live.run(os_inst.desktop_act, prompt=p.prompt,
                          mode=live_mode, session=p.session, **extra)


@app.post("/api/desktop/cua/takeover")
async def desktop_cua_takeover(p: CuaTakeoverPayload):
    """用户接管/急停；恢复必须显式确认，不自动续跑剩余命令。"""
    rt = _cua_runtime(_api.os_instance())
    if rt is None:
        return {"ok": False, "denied": True, "code": "cua_runtime_unavailable"}
    act = str(p.action or "")
    if act == "cancel":
        return rt.request_takeover(p.reason)
    if act == "resume":
        return rt.resume(confirmed=p.confirmed)
    if act == "status":
        return rt.status()
    if act == "monitor_on":
        return {"ok": rt.start_monitor(p.mode, pinned=p.pinned),
                "status": rt.status()}
    if act == "monitor_off":
        return {"ok": True, "stopped": rt.stop_monitor(),
                "status": rt.status()}
    return {"ok": False, "denied": True, "code": "unknown_action",
            "reason": "未知接管操作"}


def _perceive_resp(r) -> dict:
    """I4-01:wrapped 是唯一感知内容出口,raw 不进 API 响应。

    只显式透出系统生成的可信元数据;raw 里的页面文字/控件名/截图/窗口标题等
    外部内容一律不返回,内部 observe() 仍用 raw 生成 wrapped。
    """
    if not r.allowed:
        return {"ok": False, "denied": True, "reason": r.reason,
                "decision_id": r.decision_id}
    raw = r.raw if isinstance(r.raw, dict) else {}
    resp = {"ok": raw.get("ok", True), "wrapped": r.wrapped,
            "source": r.source, "taint": r.taint,
            "decision_id": r.decision_id}
    for key in ("available", "error"):
        if key in raw:
            resp[key] = raw[key]
    return resp
