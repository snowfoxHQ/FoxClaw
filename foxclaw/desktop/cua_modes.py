"""运行模式服务端强制：dry_run / background / drive / guide。

模式由调用方/会话显式指定，模型命令不能切换；未知模式 fail-closed 拒绝。
"""
from __future__ import annotations

MODE_DRY_RUN = "dry_run"
MODE_BACKGROUND = "background"
MODE_DRIVE = "drive"
MODE_GUIDE = "guide"
VALID_MODES = frozenset({MODE_DRY_RUN, MODE_BACKGROUND, MODE_DRIVE, MODE_GUIDE})

_GUIDE_READ_ALLOWED = frozenset({"clipboard:read", "file:read", "ui:locate", "ui:tree"})
_BACKGROUND_BLOCKED_PREFIXES = ("mouse:", "keyboard:")
_BACKGROUND_BLOCKED = frozenset({"ui:click", "window:focus"})


def default_mode(surface: str = "app") -> str:
    return MODE_DRY_RUN if str(surface or "").lower() == "cli" else MODE_BACKGROUND


def enforce(mode: str, action: str, args: dict | None = None) -> dict:
    m = str(mode or "")
    if m not in VALID_MODES:
        return {"ok": False, "allowed": False, "blocked": True,
                "reason": f"未知运行模式: {m or '(空)'}", "mode": m}
    if m == MODE_GUIDE:
        if action in _GUIDE_READ_ALLOWED:
            return {"ok": True, "allowed": True, "mode": m}
        return {"ok": True, "allowed": False, "blocked": True,
                "reason": f"guide 模式拒绝执行命令: {action}", "mode": m}
    if m == MODE_BACKGROUND:
        if action.startswith(_BACKGROUND_BLOCKED_PREFIXES) or action in _BACKGROUND_BLOCKED:
            return {"ok": True, "allowed": False, "blocked": True,
                    "reason": f"background 模式不移动指针/不抢占前台: {action}",
                    "mode": m}
        return {"ok": True, "allowed": True, "mode": m}
    if m == MODE_DRY_RUN:
        return {"ok": True, "allowed": True, "dry_run": True, "mode": m}
    return {"ok": True, "allowed": True, "mode": MODE_DRIVE}
