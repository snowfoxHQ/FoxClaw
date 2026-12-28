"""生产接线：观察流变化门控、流式规划命令循环、即时指令与用户接管。

模型/调用方只产候选命令；所有命令仍逐条经过 desktop_act 授权边界，
拒绝/无效/画面变化/用户接管立即停，不重试、不替换。
"""
from __future__ import annotations

import asyncio
import os
import threading
from contextlib import contextmanager, nullcontext

from .cua_commands import CommandStreamParser, ParsedCommand
from .cua_command_policy import (cua_command_allow_rules, filter_commands,
                                 instant_allowed)
from .cua_decider import CuaDecider
from .cua_instant import InstantCommandMatcher
from .cua_modes import MODE_DRIVE, MODE_DRY_RUN, VALID_MODES
from .cua_takeover import (PhysicalInputMonitor, TakeoverController,
                           TakeoverDetector, TakeoverSignal)
from .frame_stream import ChangeGate
from ..skills.cua_stream import cua_stream_act

_MAX_LINES = 64
_MAX_LINE_LEN = 4096


def parse_command_lines(script: str = "", commands=None) -> tuple[list[ParsedCommand], str]:
    """把脚本文本/命令列表解析为受限命令流；超限直接拒绝，不猜测。"""
    if script and commands:
        return [], "script 与 commands 不能同时提供"
    lines = []
    if commands is not None:
        if not isinstance(commands, list) or len(commands) > _MAX_LINES:
            return [], f"命令条数超过上限 {_MAX_LINES}"
        for item in commands:
            if not isinstance(item, str) or "\n" in item or "\r" in item \
                    or len(item) > _MAX_LINE_LEN:
                return [], "命令格式或长度无效"
            lines.append(item)
    elif script:
        if len(script) > _MAX_LINES * _MAX_LINE_LEN:
            return [], "脚本文本超过上限"
        lines = [s for s in script.replace("\r\n", "\n").split("\n") if s.strip()]
        if len(lines) > _MAX_LINES:
            return [], f"命令条数超过上限 {_MAX_LINES}"
    if not lines:
        return [], "未提供命令"
    parser = CommandStreamParser(max_line_len=_MAX_LINE_LEN)
    out = []
    for line in lines:
        out.extend(parser.feed(line + "\n"))
    return out, ""


class CuaRuntime:
    """把已实现的观察流/变化门控/规划器/命令循环/接管接成可用运行态。"""

    def __init__(self, *, desktop_act, frame_stream, planner=None,
                 validator=None, decider=None, takeover=None, detector=None,
                 monitor_factory=None, change_gate=None, instant=None,
                 wait_fn=None, allowed_commands=None):
        self.desktop_act = desktop_act
        self.frame_stream = frame_stream
        self.planner = planner
        self.validator = validator
        self.decider = decider or CuaDecider()
        self.takeover = takeover or TakeoverController()
        self.detector = detector or TakeoverDetector()
        self.change_gate = change_gate or ChangeGate()
        self.instant = instant or InstantCommandMatcher()
        self.wait_fn = wait_fn
        self.allowed_commands = (cua_command_allow_rules()
                                 if allowed_commands is None else list(allowed_commands))
        self._monitor_factory = monitor_factory
        self._monitor = None
        self._pinned = False
        self._auto_owned = False
        self._control_owners: set = set()
        self._lock = threading.RLock()

    @property
    def monitor(self):
        return self._monitor

    def start_monitor(self, mode: str = "drive", *, pinned: bool = False,
                      auto: bool = False) -> bool:
        """启动物理输入轮询器；双 Esc 全模式生效，drive/dry_run 键鼠输入触发接管。"""
        if mode and str(mode) not in VALID_MODES:
            return False
        with self._lock:
            if self._monitor is not None and self._monitor.is_running():
                if getattr(self._monitor, "mode", "") == mode:
                    if pinned:
                        self._pinned = True
                    if auto:
                        self._auto_owned = True
                    return False
                self._stop_monitor_locked()
            factory = self._monitor_factory or (
                lambda d, c, mode: PhysicalInputMonitor(d, c, mode=mode))
            mon = factory(self.detector, self.takeover, mode=mode)
            self._monitor = mon
            self._pinned = bool(pinned)
            self._auto_owned = bool(auto)
            try:
                mon.start()
            except Exception:
                self._monitor = None
                self._pinned = False
                self._auto_owned = False
                return False
            return True

    def _stop_monitor_locked(self) -> None:
        mon = self._monitor
        self._monitor = None
        self._pinned = False
        self._auto_owned = False
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass

    def stop_monitor(self) -> bool:
        with self._lock:
            had = self._monitor is not None
            self._stop_monitor_locked()
            return had

    def register_owner(self, owner) -> None:
        """登记一个正在进行桌面操控的调用方；其动作期间自动保持物理输入监控。"""
        with self._lock:
            self._control_owners.add(owner)

    def unregister_owner(self, owner) -> None:
        with self._lock:
            self._control_owners.discard(owner)
            if not self._control_owners and self._auto_owned and not self._pinned:
                self._stop_monitor_locked()

    def is_taken_over(self) -> bool:
        return self.takeover.is_cancelled()

    @contextmanager
    def action_context(self, mode: str = ""):
        """Agent 执行桌面动作前后：自动开启物理输入监控、屏蔽自身注入并复检接管。

        有 active owner（任务级）时监控保持到 owner 结束；无 owner 时仅覆盖本次动作。
        yield False 表示人类已接管，调用方必须拒绝执行。
        """
        if self.takeover.is_cancelled():
            yield False
            return
        target = str(mode or "") or MODE_DRIVE
        mon = None
        started_transient = False
        with self._lock:
            has_owner = bool(self._control_owners)
            cur = self._monitor
            running = cur is not None and cur.is_running()
            cur_mode = getattr(cur, "mode", "") if running else ""
            need_upgrade = bool(
                running and target in ("drive", "dry_run")
                and cur_mode in ("background", "guide"))
            if target in VALID_MODES and (not running or need_upgrade):
                started = self.start_monitor(target, auto=has_owner)
                started_transient = bool(started and not has_owner)
            mon = self._monitor
        ctx = (mon.agent_input() if mon is not None
               and hasattr(mon, "agent_input") else nullcontext())
        try:
            with ctx:
                if self.takeover.is_cancelled():
                    yield False
                    return
                yield True
        finally:
            with self._lock:
                if started_transient and not self._control_owners \
                        and self._monitor is mon:
                    self._stop_monitor_locked()

    @contextmanager
    def _monitoring(self, mode: str, enabled: bool):
        target = str(mode or "") or MODE_DRY_RUN
        started = False
        if enabled and target in VALID_MODES:
            with self._lock:
                cur = self._monitor
                running = cur is not None and cur.is_running()
            if not running:
                started = self.start_monitor(target)
        try:
            yield
        finally:
            if started:
                with self._lock:
                    if (not self._pinned and not self._auto_owned
                            and not self._control_owners):
                        self._stop_monitor_locked()

    def request_takeover(self, reason: str = "api") -> dict:
        sig = self.takeover.request(TakeoverSignal(kind="user_input", action="pause",
                                                   detail=str(reason or "api")))
        return {"ok": True, "status": "takeover", "kind": sig.kind,
                "reason": self.takeover.reason()}

    def resume(self, *, confirmed: bool = False) -> dict:
        if not confirmed:
            return {"ok": False, "denied": True,
                    "reason": "用户接管恢复需要显式确认"}
        ok = self.takeover.resume(confirmed=True)
        return {"ok": ok, "status": "resumed" if ok else "not_cancelled"}

    def status(self) -> dict:
        with self._lock:
            running = self._monitor is not None and self._monitor.is_running()
        return {"cancelled": self.takeover.is_cancelled(),
                "reason": self.takeover.reason(),
                "monitor_running": running,
                "auto_monitoring": bool(self._auto_owned),
                "control_owners": len(self._control_owners),
                "planner_active": bool(self.planner is not None and self.planner.active()),
                "allowed_commands": list(self.allowed_commands)}

    def current_frame_id(self, lease_id: str) -> str:
        if not lease_id or not self.frame_stream.lease_valid(lease_id):
            return ""
        return self.frame_stream.latest_frame_id(lease_id)

    async def capture_frame(self, lease_id: str, *, force: bool = False) -> dict:
        """采集授权帧并生成变化门控唤醒；只返回公开元数据，不返回原始图像。"""
        rec = await self.frame_stream.capture_frame(lease_id, force=force)
        if rec is None:
            return {"ok": False, "status": "no_new_frame",
                    "frame_id": self.current_frame_id(lease_id)}
        event = self.frame_stream.make_gate_event(rec)
        wake = self.change_gate.consume(event, waiting=True, authorized=True) if event else None
        return {"ok": True, "frame_id": rec.frame_id, "public": rec.public(),
                "change": event, "wakeup": wake}

    async def run_commands(self, commands, *, plan_frame_id: str,
                           current_frame_id_fn=None, session: str = "",
                           mode: str = "", task_context=None,
                           monitor: bool = True, **act_kwargs) -> dict:
        mode = str(mode or "").strip() or MODE_DRY_RUN
        if self.takeover.is_cancelled():
            return {"ok": False, "status": "cancelled",
                    "reason": "用户接管已激活，需显式确认恢复",
                    "results": [], "trace": [{"event": "cancelled"}]}
        commands = filter_commands(commands, self.allowed_commands)
        with self._monitoring(mode, monitor):
            return await cua_stream_act(
                self.desktop_act, commands, plan_frame_id=plan_frame_id,
                current_frame_id_fn=current_frame_id_fn, decider=self.decider,
                takeover=self.takeover, validator=self.validator,
                wait_fn=self.wait_fn, task_context=task_context,
                session=session, mode=mode, **act_kwargs)

    async def run_instant(self, text: str, *, frame_id: str,
                          session: str = "", mode: str = "",
                          monitor: bool = True) -> dict:
        mode = str(mode or "").strip() or MODE_DRY_RUN
        matched = self.instant.match(text)
        if matched is None:
            return {"ok": False, "status": "no_match",
                    "reason": "即时命令未命中，不猜测"}
        if not instant_allowed(matched, self.allowed_commands):
            return {"ok": False, "status": "rejected_command",
                    "reason": "即时命令不在允许清单内"}
        return await self.run_commands(
            [matched["command"]], plan_frame_id=frame_id,
            current_frame_id_fn=lambda: frame_id,
            session=session, mode=mode, monitor=monitor)

    async def plan_and_run(self, *, frame_id: str, task_goal: str,
                           frame_summary: str = "", history=None,
                           session: str = "", mode: str = "",
                           monitor: bool = True) -> dict:
        mode = str(mode or "").strip() or MODE_DRY_RUN
        if self.planner is None or not self.planner.active():
            return {"ok": False, "status": "planner_unavailable",
                    "reason": "规划器未配置，不调用模型"}
        if self.takeover.is_cancelled():
            return {"ok": False, "status": "cancelled",
                    "reason": "用户接管已激活，需显式确认恢复",
                    "results": [], "trace": [{"event": "cancelled"}]}
        with self._monitoring(mode, monitor):
            commands = await asyncio.to_thread(
                lambda: list(self.planner.commands(
                    task_goal, frame_id=frame_id, frame_summary=frame_summary,
                    history=history, cancel_check=self.takeover.is_cancelled)))
            if self.takeover.is_cancelled():
                return {"ok": False, "status": "cancelled",
                        "reason": "用户接管/急停取消",
                        "results": [], "trace": [{"event": "cancelled"}]}
            commands = filter_commands(commands, self.allowed_commands)
            if not commands:
                return {"ok": True, "status": "empty_plan",
                        "results": [], "trace": []}
            return await cua_stream_act(
                self.desktop_act, commands, plan_frame_id=frame_id,
                current_frame_id_fn=lambda: frame_id, decider=self.decider,
                takeover=self.takeover, validator=self.validator,
                wait_fn=self.wait_fn, session=session, mode=mode)


def default_validator(desktop_service):
    """生产用确定性元素重查：直接同步枚举 UIA 树，不返回给模型。"""
    from .uia import ui_tree_sync

    def _tree(target: str = "") -> dict:
        try:
            return ui_tree_sync(target)
        except Exception:
            return {"ok": False}

    return _tree


def default_wait_fn(desktop_service):
    """生产用只读条件等待：直接复用本地 UIA/OCR 同步感知，不经模型或操作通道。"""
    from .uia import ui_tree_sync
    from .ocr import ocr_sync
    from .cua_wait import wait_until

    def perceive(source: str) -> dict:
        return ui_tree_sync() if source == "uia" else ocr_sync()

    return lambda condition, *, cancel_check=None: wait_until(
        condition, perceive=perceive, cancel_check=cancel_check)


def _cua_provider_override(router) -> str:
    forced = str(os.environ.get("FOXCLAW_CUA_PROVIDER", "")).strip().lower()
    if not forced or router is None:
        return ""
    try:
        provs = router.info().get("available_providers") or []
    except Exception:
        return ""
    if any(isinstance(p, dict) and p.get("provider") == forced
           and p.get("configured") for p in provs):
        return forced
    return ""


def _router_stream_fn(router, provider_override: str = ""):
    """把 ModelRouter.stream 适配成 CuaPlanner 的 stream_fn(messages) 契约。"""
    def _stream(messages):
        system, rest = "", []
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            if m.get("role") == "system" and not system:
                system = str(m.get("content") or "")
            else:
                rest.append(m)
        last = ""
        kw = {"max_tokens": 1024, "agent_id": "cua_planner"}
        if provider_override:
            kw["provider_override"] = provider_override
        for chunk in router.stream(system, rest, **kw):
            if chunk:
                last = str(chunk)
                yield chunk
        if last and not last.endswith(("\n", "\r")):
            yield "\n"

    return _stream


def build_cua_runtime(os_inst, *, planner=None, monitor_factory=None,
                      wait_fn=None, allowed_commands=None) -> CuaRuntime:
    """在能力中枢按现有服务装配 CUA 运行态（不发网络请求、不启线程）。"""
    from .cua_planner import CuaPlanner, PlannerConfig
    from .cua_locate import ElementValidator

    cfg = PlannerConfig.from_env()
    router = getattr(os_inst, "router", None)
    if planner is not None:
        _planner = planner
    elif cfg.configured:
        _planner = CuaPlanner(cfg)
    elif router is not None and not getattr(router, "is_stub", True):
        _planner = CuaPlanner(
            PlannerConfig(),
            stream_fn=_router_stream_fn(
                router, provider_override=_cua_provider_override(router)))
    else:
        _planner = None
    return CuaRuntime(
        desktop_act=os_inst.desktop_act,
        frame_stream=os_inst.frame_stream,
        planner=_planner,
        validator=ElementValidator(tree_fn=default_validator(os_inst.desktop_service)),
        monitor_factory=monitor_factory,
        wait_fn=wait_fn or default_wait_fn(os_inst.desktop_service),
        allowed_commands=allowed_commands,
    )


__all__ = ["CuaRuntime", "parse_command_lines", "default_validator",
           "build_cua_runtime"]
