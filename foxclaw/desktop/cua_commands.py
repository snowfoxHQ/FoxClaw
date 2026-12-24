"""受限流式命令协议：增量解析、白名单校验、归一化为 desktop action。

每行必须是完整单一命令；未知/畸形命令返回 invalid（调用方丢弃并记录，不猜测）。
仅解析与归一化，不执行任何动作。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

_ALLOWED_KEYS = frozenset(
    set("abcdefghijklmnopqrstuvwxyz0123456789") | {
        "enter", "tab", "esc", "escape", "backspace", "delete", "space",
        "left", "up", "right", "down", "home", "end", "pageup", "pagedown",
        "ctrl", "control", "alt", "shift", "win", "cmd", "meta", "super",
        "insert", "capslock", "numlock", "scrolllock", "printscreen", "pause",
        "apps", "return", "spacebar", "plus", "equals", "minus",
    } | {f"f{n}" for n in range(1, 13)}
)


@dataclass(frozen=True)
class ParsedCommand:
    kind: str                      # action | wait | done | ask | invalid
    action: str = ""
    args: dict = field(default_factory=dict)
    raw: str = ""
    line_no: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.kind != "invalid"


def _invalid(raw: str, error: str, line_no: int) -> ParsedCommand:
    return ParsedCommand(kind="invalid", raw=raw, line_no=line_no, error=error)


def _quoted(rest: str, *, allow_empty: bool = False) -> str | None:
    text = rest.strip()
    if not text.startswith('"'):
        return None
    try:
        value = json.loads(text)
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    if not allow_empty and not value:
        return None
    if any(ord(ch) < 0x20 and ch not in "\t" for ch in value):
        return None
    return value


def _ints(rest: str, count: int) -> list[int] | None:
    parts = rest.split()
    if len(parts) != count:
        return None
    out = []
    for p in parts:
        try:
            v = int(p, 10)
        except (TypeError, ValueError):
            return None
        if abs(v) > 1_000_000:
            return None
        out.append(v)
    return out


def parse_command_line(line: str, *, line_no: int = 0) -> ParsedCommand:
    raw = str(line or "").strip()
    if not raw:
        return _invalid(raw, "空命令", line_no)
    parts = raw.split(None, 1)
    cmd = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("wait", "done"):
        if rest:
            return _invalid(raw, f"{cmd} 不接受参数", line_no)
        return ParsedCommand(kind=cmd, raw=raw, line_no=line_no)

    if cmd == "ask":
        question = _quoted(rest)
        if question is None:
            return _invalid(raw, "ask 需要带引号的问题", line_no)
        return ParsedCommand(kind="ask", args={"question": question},
                             raw=raw, line_no=line_no)

    if cmd in ("wait_for", "wait_gone", "wait_element"):
        value = _quoted(rest)
        if value is None or not value.strip():
            return _invalid(raw, f"{cmd} 需要带引号的条件文本", line_no)
        cond = ({"kind": "element", "name": value.strip(), "source": "uia"}
                if cmd == "wait_element" else
                {"kind": "text" if cmd == "wait_for" else "absent",
                 "contains": value, "source": "both"})
        return ParsedCommand(kind="wait_until", args={"condition": cond},
                             raw=raw, line_no=line_no)

    if cmd == "click" and rest.startswith("#"):
        num = rest[1:].strip()
        if not num.isdigit() or int(num) <= 0:
            return _invalid(raw, "元素编号必须是正整数", line_no)
        return ParsedCommand(kind="action", action="ui:click",
                             args={"locator": {"index": int(num)}},
                             raw=raw, line_no=line_no)

    if cmd in ("click", "double_click"):
        xy = _ints(rest, 2)
        if xy is None:
            return _invalid(raw, f"{cmd} 需要两个整数坐标", line_no)
        action = "mouse:click" if cmd == "click" else "mouse:double_click"
        return ParsedCommand(kind="action", action=action,
                             args={"x": xy[0], "y": xy[1]}, raw=raw, line_no=line_no)

    if cmd == "drag":
        xy = _ints(rest, 4)
        if xy is None:
            return _invalid(raw, "drag 需要四个整数坐标", line_no)
        return ParsedCommand(kind="action", action="mouse:drag",
                             args={"x": xy[0], "y": xy[1],
                                   "x2": xy[2], "y2": xy[3]},
                             raw=raw, line_no=line_no)

    if cmd == "type":
        text = _quoted(rest)
        if text is None or len(text) > 4096:
            return _invalid(raw, "type 需要带引号的非空文本", line_no)
        return ParsedCommand(kind="action", action="keyboard:type",
                             args={"text": text}, raw=raw, line_no=line_no)

    if cmd == "press":
        token = rest.strip().lower()
        if not token or any(ch.isspace() for ch in token):
            return _invalid(raw, "press 需要按键或组合键", line_no)
        keys = token.split("+")
        if len(keys) > 4 or any(not k or k not in _ALLOWED_KEYS for k in keys):
            return _invalid(raw, "按键不在白名单或组合过长", line_no)
        if len(keys) == 1:
            return ParsedCommand(kind="action", action="keyboard:press",
                                 args={"keys": [keys[0]]}, raw=raw, line_no=line_no)
        return ParsedCommand(kind="action", action="keyboard:hotkey",
                             args={"keys": keys}, raw=raw, line_no=line_no)

    if cmd == "scroll":
        toks = rest.lower().split()
        if len(toks) != 2 or toks[0] not in ("up", "down", "left", "right"):
            return _invalid(raw, "scroll 需要方向与数量", line_no)
        try:
            amount = int(toks[1], 10)
        except ValueError:
            return _invalid(raw, "scroll 数量必须是整数", line_no)
        if amount < 1 or amount > 50:
            return _invalid(raw, "scroll 数量超出范围(1-50)", line_no)
        delta = amount * 120
        direction = toks[0]
        dx = delta if direction == "right" else (-delta if direction == "left" else 0)
        dy = delta if direction == "up" else (-delta if direction == "down" else 0)
        return ParsedCommand(kind="action", action="mouse:scroll",
                             args={"dx": dx, "dy": dy}, raw=raw, line_no=line_no)

    if cmd == "find":
        text = _quoted(rest)
        if text is None:
            return _invalid(raw, "find 需要带引号的非空文本", line_no)
        return ParsedCommand(kind="action", action="ui:locate",
                             args={"locator": {"name": text}},
                             raw=raw, line_no=line_no)

    return _invalid(raw, f"未知命令: {cmd}", line_no)


class CommandStreamParser:
    """行缓冲增量解析器；未以换行结束的半行留在 buffer，绝不执行。"""

    def __init__(self, *, max_line_len: int = 4096):
        self._buf = ""
        self._line_no = 0
        self._max = max(64, int(max_line_len))

    @property
    def pending(self) -> str:
        return self._buf

    def feed(self, chunk: str) -> list[ParsedCommand]:
        out: list[ParsedCommand] = []
        if not isinstance(chunk, str) or not chunk:
            return out
        self._buf += chunk
        if len(self._buf) > self._max and "\n" not in self._buf and "\r" not in self._buf:
            raw = self._buf[:200]
            self._buf = ""
            self._line_no += 1
            out.append(_invalid(raw, "行过长", self._line_no))
            return out
        while True:
            n_idx = self._buf.find("\n")
            r_idx = self._buf.find("\r")
            positions = [p for p in (n_idx, r_idx) if p != -1]
            if not positions:
                break
            pos = min(positions)
            if self._buf[pos] == "\r" and pos + 1 >= len(self._buf):
                break
            line = self._buf[:pos]
            if self._buf[pos] == "\r" and self._buf[pos + 1:pos + 2] == "\n":
                self._buf = self._buf[pos + 2:]
            else:
                self._buf = self._buf[pos + 1:]
            self._line_no += 1
            text = line.strip()
            if text:
                out.append(parse_command_line(text, line_no=self._line_no))
            if len(self._buf) > self._max and "\n" not in self._buf and "\r" not in self._buf:
                raw = self._buf[:200]
                self._buf = ""
                self._line_no += 1
                out.append(_invalid(raw, "行过长", self._line_no))
                break
        return out
