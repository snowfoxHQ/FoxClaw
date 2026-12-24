"""用户接管与全局急停：双 Esc 取消、物理输入暂停/接管、释放按键。

逻辑层可注入时钟/输入读取；默认 Windows 轮询器不自动启动（需显式 start）。
"""
from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

_KIND_DOUBLE_ESC = "double_esc"
_KIND_USER_INPUT = "user_input"
_PHYSICAL_KEYS = (0x1B, 0x01, 0x02, 0x10, 0x11, 0x12, 0x20, 0x0D, 0x09)


@dataclass
class TakeoverSignal:
    kind: str
    action: str                  # cancel | pause
    mode: str = ""
    ts: float = 0.0
    detail: str = ""


def _release_pressed_inputs() -> None:
    """尽力释放常见修饰键与鼠标按钮；失败静默，不影响急停取消。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        keyup = 0x0002
        for vk in (0x11, 0x12, 0x10, 0x5B):   # ctrl / alt / shift / win
            user32.keybd_event(vk, 0, keyup, 0)
        for flags in (0x0004, 0x0010):         # left / right button up
            user32.mouse_event(flags, 0, 0, 0, 0)
    except Exception:
        return


class TakeoverDetector:
    """双 Esc 与物理输入判定；背景/引导模式忽略普通输入，只响应双 Esc。"""

    def __init__(self, *, double_esc_window: float = 0.6,
                 pointer_tolerance_px: float = 6.0, now_fn=None):
        self.double_esc_window = max(0.05, float(double_esc_window))
        self.pointer_tolerance_px = max(0.0, float(pointer_tolerance_px))
        self._now = now_fn or time.monotonic
        self._last_esc: float | None = None
        self._last_pointer: tuple | None = None

    def handle_esc(self, now: float | None = None) -> TakeoverSignal | None:
        ts = float(self._now() if now is None else now)
        if self._last_esc is not None and (ts - self._last_esc) <= self.double_esc_window:
            self._last_esc = None
            return TakeoverSignal(kind=_KIND_DOUBLE_ESC, action="cancel", ts=ts,
                                  detail="double-esc")
        self._last_esc = ts
        return None

    def handle_key(self, key: str = "", *, mode: str = "drive",
                   now: float | None = None) -> TakeoverSignal | None:
        ts = float(self._now() if now is None else now)
        if str(key).lower() in ("esc", "escape"):
            return self.handle_esc(now=ts)
        if str(mode or "") in ("drive", "dry_run"):
            return TakeoverSignal(kind=_KIND_USER_INPUT, action="pause",
                                  mode=str(mode), ts=ts, detail=f"keyboard:{key}")
        return None

    def handle_pointer(self, pos: tuple | None = None, *, mode: str = "drive",
                       now: float | None = None) -> TakeoverSignal | None:
        ts = float(self._now() if now is None else now)
        if pos is not None:
            try:
                p = (float(pos[0]), float(pos[1]))
            except (TypeError, ValueError, IndexError):
                p = None
            if p is not None:
                prev = self._last_pointer
                self._last_pointer = p
                if prev is not None and abs(p[0] - prev[0]) <= self.pointer_tolerance_px \
                        and abs(p[1] - prev[1]) <= self.pointer_tolerance_px:
                    return None
                if prev is None:
                    return None
                if str(mode or "") in ("drive", "dry_run"):
                    return TakeoverSignal(kind=_KIND_USER_INPUT, action="pause",
                                          mode=str(mode), ts=ts, detail="pointer")
        return None

    def sync_pointer(self, pos=None) -> None:
        """Agent 自身动作结束后重置指针基线，避免把注入的位移当成人类输入。"""
        if pos is None:
            self._last_pointer = None
            return
        try:
            self._last_pointer = (float(pos[0]), float(pos[1]))
        except (TypeError, ValueError, IndexError):
            self._last_pointer = None


class TakeoverController:
    """最高优先级取消状态：触发后停止新动作、清队列，必须显式恢复。"""

    def __init__(self, *, release_fn=None):
        self._cancelled = threading.Event()
        self._reason = ""
        self._release_fn = release_fn if release_fn is not None else _release_pressed_inputs
        self._lock = threading.Lock()

    def request(self, signal: TakeoverSignal | str | None = None) -> TakeoverSignal:
        if isinstance(signal, str):
            sig = TakeoverSignal(kind=_KIND_USER_INPUT, action="pause", detail=signal)
        elif isinstance(signal, TakeoverSignal):
            sig = signal
        else:
            sig = TakeoverSignal(kind=_KIND_DOUBLE_ESC, action="cancel", detail="cancel")
        with self._lock:
            self._cancelled.set()
            self._reason = sig.kind
        try:
            self._release_fn()
        except Exception:
            pass
        return sig

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def reason(self) -> str:
        with self._lock:
            return self._reason

    def resume(self, *, confirmed: bool = False) -> bool:
        """只有用户显式确认才恢复；不自动续跑剩余计划。"""
        if not confirmed:
            return False
        with self._lock:
            self._cancelled.clear()
            self._reason = ""
        return True


class PhysicalInputMonitor:
    """Windows 低依赖轮询器（GetAsyncKeyState/GetCursorPos）；默认不启动线程。"""

    def __init__(self, detector: TakeoverDetector, controller: TakeoverController, *,
                 mode: str = "drive", poll_interval: float = 0.03,
                 key_state_fn=None, cursor_fn=None):
        self.detector = detector
        self.controller = controller
        self.mode = mode
        self.poll_interval = max(0.01, float(poll_interval))
        self._key_state = key_state_fn or self._win_key_state
        self._cursor = cursor_fn or self._win_cursor_pos
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._prev_down: set[int] = set()
        self._lock = threading.RLock()
        self._agent_depth = 0

    @staticmethod
    def _win_key_state(vk: int) -> bool:
        try:
            import ctypes
            return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)
        except Exception:
            return False

    @staticmethod
    def _win_cursor_pos():
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return (pt.x, pt.y)
        except Exception:
            return None
        return None

    def poll_once(self):
        with self._lock:
            if self._agent_depth > 0:
                return None
            # Esc 边沿触发 -> 双击判定
            esc_down = bool(self._key_state(0x1B))
            prev_esc = 0x1B in self._prev_down
            if esc_down and not prev_esc:
                sig = self.detector.handle_esc()
                if sig is not None:
                    self.controller.request(sig)
                    return sig
            if esc_down:
                self._prev_down.add(0x1B)
            else:
                self._prev_down.discard(0x1B)
            # 其它物理输入：用于 drive/dry_run 接管；background/guide 忽略普通输入
            if self.mode in ("drive", "dry_run"):
                for vk in _PHYSICAL_KEYS:
                    down = bool(self._key_state(vk))
                    if down and vk not in self._prev_down:
                        self._prev_down.add(vk)
                        sig = self.detector.handle_key(f"vk:{vk}", mode=self.mode)
                        if sig is not None:
                            self.controller.request(sig)
                            return sig
                    elif not down:
                        self._prev_down.discard(vk)
                pos = self._cursor()
                sig = self.detector.handle_pointer(pos, mode=self.mode)
                if sig is not None:
                    self.controller.request(sig)
                    return sig
            return None

    @contextmanager
    def agent_input(self):
        """Agent 注入键鼠期间暂停人类输入判定，结束后以当前状态重建基线。

        -agent 用 SetCursorPos/mouse_event/keybd_event 驱动桌面，若不做基线同步，
        自己的位移与按键会被误判为人类接管。
        """
        with self._lock:
            self._agent_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._agent_depth -= 1
                if self._agent_depth == 0:
                    self._sync_baseline_locked()

    def _sync_baseline_locked(self) -> None:
        try:
            sync = getattr(self.detector, "sync_pointer", None)
            if callable(sync):
                sync(self._cursor())
        except Exception:
            pass
        try:
            for vk in _PHYSICAL_KEYS:
                if bool(self._key_state(vk)):
                    self._prev_down.add(vk)
                else:
                    self._prev_down.discard(vk)
        except Exception:
            pass

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop.clear()

        def _loop():
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except Exception:
                    pass
                self._stop.wait(self.poll_interval)

        self._thread = threading.Thread(target=_loop, name="foxclaw-takeover",
                                        daemon=True)
        self._thread.start()
        return True

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)
        self._thread = None
