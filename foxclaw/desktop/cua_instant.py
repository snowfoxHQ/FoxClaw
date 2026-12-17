"""本地即时命令匹配器：简单明确指令毫秒级命中，不调用模型。

只产出 ParsedCommand，调用方仍走与 Planner 相同的归一化/运行模式/desktop_act 安全门。
匹配不到返回 None（原样交给模型/标准链路），不猜测。
"""
from __future__ import annotations

import copy
import re

from .cua_commands import ParsedCommand, parse_command_line

_SCROLL_EN = re.compile(r"^(?:scroll\s+)?(up|down|left|right)(?:\s+(\d+))?$", re.I)
_SCROLL_CN = re.compile(r"^(?:向|往)?(上|下|左|右)(?:滚动|滚|滑|翻)(?:\s*(\d+))?$")
_PAGE_DOWN = re.compile(r"^(?:page\s+down|pagedown|下一页|翻到下一页)$", re.I)
_PAGE_UP = re.compile(r"^(?:page\s+up|pageup|上一页|翻到上一页)$", re.I)
_ZOOM_IN = re.compile(r"^(?:zoom\s+in|放大)$", re.I)
_ZOOM_OUT = re.compile(r"^(?:zoom\s+out|缩小)$", re.I)
_NEXT_TAB = re.compile(r"^(?:next\s+tab|下一标签|下一个标签)$", re.I)
_PREV_TAB = re.compile(r"^(?:prev\s+tab|previous\s+tab|上一标签|上一个标签)$", re.I)
_AGAIN = re.compile(r"^(?:again|repeat|再来一次|再试一次)$", re.I)
_MORE = re.compile(r"^(?:a\s+little\s+more|more|再来一点|再滚一点)$", re.I)
_PRESS = re.compile(r"^(?:press\s+|按(?:下)?\s*)(.+)$", re.I)
_CLICK = re.compile(r"^(?:click|点击)\s+(.+)$", re.I)
_FIND = re.compile(r"^(?:find|查找)\s+(.+)$", re.I)
_TYPE = re.compile(r"^(?:type|输入|打字)\s+(.+)$", re.I)

_DIR_CN = {"上": "up", "下": "down", "左": "left", "右": "right"}
_DIR_DELTA = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}


class InstantCommandMatcher:
    def __init__(self, *, max_text_len: int = 100):
        self.max_text_len = max(1, int(max_text_len))
        self._last_command: ParsedCommand | None = None
        self._last_scroll: tuple[str, int] | None = None

    def _remember(self, result: dict) -> dict:
        cmd = result["command"]
        self._last_command = copy.deepcopy(cmd)
        if cmd.action == "mouse:scroll":
            dx = int(cmd.args.get("dx", 0) or 0)
            dy = int(cmd.args.get("dy", 0) or 0)
            if dx:
                self._last_scroll = ("right" if dx > 0 else "left",
                                     max(1, abs(dx) // 120))
            elif dy:
                self._last_scroll = ("up" if dy > 0 else "down",
                                     max(1, abs(dy) // 120))
            else:
                self._last_scroll = None
        elif cmd.action and cmd.action != "wait":
            self._last_scroll = None
        return result

    @staticmethod
    def _result(cmd: ParsedCommand | None, rule: str, reason: str) -> dict | None:
        if cmd is None or not cmd.ok:
            return None
        return {"command": cmd, "rule": rule, "reason": reason}

    def _scroll(self, direction: str, amount: int, raw: str, rule: str,
                reason: str) -> dict | None:
        if amount < 1 or amount > 50:
            return None
        sx, sy = _DIR_DELTA[direction]
        args = {"dx": sx * amount * 120, "dy": sy * amount * 120}
        cmd = ParsedCommand(kind="action", action="mouse:scroll", args=args,
                            raw=raw, line_no=0)
        return self._result(cmd, rule, reason)

    def match(self, text: str) -> dict | None:
        raw = str(text or "").strip()
        if not raw or len(raw) > 200 or "\n" in raw or "\r" in raw:
            return None
        if _AGAIN.match(raw):
            if self._last_command is None:
                return None
            cmd = copy.deepcopy(self._last_command)
            cmd = ParsedCommand(kind=cmd.kind, action=cmd.action, args=cmd.args,
                                raw=raw, line_no=0)
            return self._result(cmd, "repeat", "重复上一条即时命令")
        if _MORE.match(raw):
            if self._last_scroll is None:
                return None
            direction, amount = self._last_scroll
            res = self._scroll(direction, min(50, amount + 1), raw,
                               "scroll_more", "上一条滚动增加一档")
            if res is None:
                return None
            return self._remember(res)

        m = _SCROLL_EN.match(raw) or _SCROLL_CN.match(raw)
        if m:
            direction = m.group(1)
            if direction in _DIR_CN:
                direction = _DIR_CN[direction]
            try:
                amount = int(m.group(2)) if m.group(2) else 1
            except (TypeError, ValueError):
                return None
            res = self._scroll(direction, amount, raw, "scroll",
                               f"本地滚动命令: {direction} {amount}")
            return self._remember(res) if res else None

        if _PAGE_DOWN.match(raw):
            res = self._scroll("down", 5, raw, "page", "本地翻页命令")
            return self._remember(res) if res else None
        if _PAGE_UP.match(raw):
            res = self._scroll("up", 5, raw, "page", "本地翻页命令")
            return self._remember(res) if res else None
        if _ZOOM_IN.match(raw):
            cmd = parse_command_line("press ctrl+plus")
            res = self._result(cmd, "zoom", "本地缩放命令")
            return self._remember(res) if res else None
        if _ZOOM_OUT.match(raw):
            cmd = parse_command_line("press ctrl+minus")
            res = self._result(cmd, "zoom", "本地缩放命令")
            return self._remember(res) if res else None
        if _NEXT_TAB.match(raw):
            cmd = parse_command_line("press ctrl+tab")
            res = self._result(cmd, "tab", "本地标签页切换")
            return self._remember(res) if res else None
        if _PREV_TAB.match(raw):
            cmd = parse_command_line("press ctrl+shift+tab")
            res = self._result(cmd, "tab", "本地标签页切换")
            return self._remember(res) if res else None

        m = _PRESS.match(raw)
        if m:
            cmd = parse_command_line("press " + m.group(1).strip())
            res = self._result(cmd, "press", "本地按键命令")
            return self._remember(res) if res else None
        m = _CLICK.match(raw)
        if m:
            rest = m.group(1).strip()
            if rest.startswith("#"):
                rest = rest[1:].strip()
                cmd = parse_command_line("click #" + rest) if rest.isdigit() else None
            else:
                cmd = parse_command_line("click " + rest)
            res = self._result(cmd, "click", "本地点击命令")
            return self._remember(res) if res else None
        m = _FIND.match(raw)
        if m:
            rest = m.group(1).strip()
            if not rest.startswith('"'):
                rest = '"' + rest.replace('"', "") + '"'
            cmd = parse_command_line("find " + rest)
            res = self._result(cmd, "find", "本地查找命令")
            return self._remember(res) if res else None
        m = _TYPE.match(raw)
        if m:
            rest = m.group(1).strip()
            if len(rest) > self.max_text_len:
                return None
            cmd = parse_command_line("type " + rest) if rest.startswith('"') \
                else ParsedCommand(kind="action", action="keyboard:type",
                                   args={"text": rest}, raw=raw, line_no=0)
            res = self._result(cmd, "type", "本地文本输入命令")
            return self._remember(res) if res else None
        return None
