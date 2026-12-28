"""CUA 命令级白名单：只能收窄已支持的命令集，绝不放宽语法或默认拒绝。

配置不认识的名字一律忽略；无法引入 shell/文件等 parser 之外的动作。
命中禁用命令时转为 invalid 交统一命令循环立即停止，不静默跳过后续命令。
"""
from __future__ import annotations

import os

from .cua_commands import ParsedCommand

DEFAULT_CUA_COMMANDS = (
    "click", "double_click", "drag", "type", "press", "scroll", "find",
    "wait", "done", "ask", "wait_for", "wait_gone", "wait_element",
)

def cua_command_allow_rules(env_value: str | None = None) -> list[str]:
    """解析白名单；留空用全量默认，none 全关，其余与默认集合求交集。"""
    raw = os.environ.get("FOXCLAW_CUA_COMMANDS", "") if env_value is None else env_value
    text = str(raw or "").strip()
    if not text:
        return list(DEFAULT_CUA_COMMANDS)
    items = [s.strip().lower() for s in text.split(",") if s.strip()]
    if items == ["none"]:
        return []
    return [c for c in DEFAULT_CUA_COMMANDS if c in items]


_ACTION_TO_COMMAND = {
    "mouse:scroll": "scroll",
    "mouse:click": "click",
    "ui:click": "click",
    "mouse:double_click": "double_click",
    "mouse:drag": "drag",
    "keyboard:type": "type",
    "keyboard:press": "press",
    "keyboard:hotkey": "press",
    "ui:locate": "find",
}


def command_key(cmd: ParsedCommand) -> str:
    raw = str(getattr(cmd, "raw", "") or "").strip()
    first = raw.split(None, 1)[0].lower() if raw else ""
    if first in DEFAULT_CUA_COMMANDS:
        return first
    action = str(getattr(cmd, "action", "") or "")
    return _ACTION_TO_COMMAND.get(action, first)


def filter_commands(commands, allowed) -> list[ParsedCommand]:
    """禁用命令转成 invalid（让统一循环立即停），不静默丢弃、不替换动作。"""
    allow = set(allowed if allowed is not None else DEFAULT_CUA_COMMANDS)
    out = []
    for cmd in commands:
        if not isinstance(cmd, ParsedCommand):
            out.append(cmd)
            continue
        key = command_key(cmd)
        if cmd.kind == "invalid" or key == "" or not allow:
            if cmd.kind != "invalid":
                out.append(ParsedCommand(kind="invalid", error="命令不在允许清单内",
                                         raw=str(cmd.raw or "")[:200],
                                         line_no=getattr(cmd, "line_no", 0)))
            else:
                out.append(cmd)
            continue
        if key not in allow:
            out.append(ParsedCommand(kind="invalid", error=f"命令不在允许清单内: {key}",
                                     raw=str(cmd.raw or "")[:200],
                                     line_no=getattr(cmd, "line_no", 0)))
        else:
            out.append(cmd)
    return out


def instant_allowed(matched: dict, allowed) -> bool:
    """即时命令按实际动作映射回基础命令，再对照白名单。"""
    allow = set(allowed if allowed is not None else DEFAULT_CUA_COMMANDS)
    if not isinstance(matched, dict) or not allow:
        return False
    return command_key(matched.get("command")) in allow


def action_allowed(action: str, allowed) -> bool:
    """桌面动作名对照命令级白名单；未映射动作 fail-closed。"""
    allow = set(allowed if allowed is not None else DEFAULT_CUA_COMMANDS)
    if not allow:
        return False
    key = _ACTION_TO_COMMAND.get(str(action or "").strip(), "")
    return bool(key) and key in allow


__all__ = ["DEFAULT_CUA_COMMANDS", "cua_command_allow_rules",
           "filter_commands", "instant_allowed", "action_allowed"]
