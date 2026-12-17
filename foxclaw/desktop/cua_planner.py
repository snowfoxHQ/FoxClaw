"""流式规划器（Planner）适配器：一行一条受限命令，只产出候选命令，不执行。

默认未配置即 inactive（零网络请求）；非回环端点必须显式 allow_cloud 才允许。
规划器上下文仅含任务目标、帧摘要/ID、有限步历史，不注入未授权原始内容。
"""
from __future__ import annotations

import ipaddress
import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterator

from .cua_commands import CommandStreamParser, ParsedCommand

SYSTEM_PROMPT = (
    "You are a desktop planner. Reply with exactly one command per line, using only:\n"
    "click x y\n"
    "double_click x y\n"
    "type \"text\"\n"
    "press ctrl+c\n"
    "scroll up|down|left|right amount\n"
    "drag x1 y1 x2 y2\n"
    "click #N\n"
    "find \"text\"\n"
    "wait\n"
    "done\n"
    "ask \"question\"\n"
    "No shell, no filesystem commands, no explanations, no extra text."
)


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _is_loopback_url(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(str(url or "")).hostname or ""
    except Exception:
        return False
    host = host.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class PlannerConfig:
    url: str = ""
    model: str = ""
    token: str = ""
    timeout: float = 20.0
    allow_cloud: bool = False

    @classmethod
    def from_env(cls) -> "PlannerConfig":
        try:
            timeout = float(os.environ.get("FOXCLAW_CUA_PLANNER_TIMEOUT", "") or 20.0)
            if timeout <= 0:
                timeout = 20.0
        except (TypeError, ValueError):
            timeout = 20.0
        return cls(
            url=os.environ.get("FOXCLAW_CUA_PLANNER_URL", "").strip(),
            model=os.environ.get("FOXCLAW_CUA_PLANNER_MODEL", "").strip(),
            token=os.environ.get("FOXCLAW_CUA_PLANNER_TOKEN", "").strip(),
            timeout=timeout,
            allow_cloud=_truthy(os.environ.get("FOXCLAW_CUA_PLANNER_ALLOW_CLOUD")),
        )

    @property
    def scheme_ok(self) -> bool:
        try:
            return urllib.parse.urlparse(str(self.url or "")).scheme in ("http", "https")
        except Exception:
            return False

    @property
    def local(self) -> bool:
        return _is_loopback_url(self.url)

    @property
    def configured(self) -> bool:
        if not self.url or not self.model or not self.scheme_ok:
            return False
        return self.local or bool(self.allow_cloud)


def build_messages(task_goal: str, *, frame_summary: str = "",
                   history: list | None = None, frame_id: str = "",
                   system_prompt: str = SYSTEM_PROMPT) -> list[dict]:
    """构造受限规划上下文；只使用截断摘要/有限历史，不接受原始帧或未授权内容。"""
    parts = [f"Task: {str(task_goal or '')[:2000]}"]
    if frame_id:
        parts.append(f"Frame: {str(frame_id)[:128]}")
    if frame_summary:
        parts.append("Observation summary:\n" + str(frame_summary)[:2000])
    hist_lines = []
    for item in list(history or [])[-5:]:
        if isinstance(item, dict):
            action = str(item.get("action") or "")[:64]
            outcome = str(item.get("result") or item.get("status") or "")[:200]
            hist_lines.append(f"- {action}: {outcome}")
        else:
            hist_lines.append("- " + str(item)[:200])
    if hist_lines:
        parts.append("Recent history:\n" + "\n".join(hist_lines))
    return [{"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(parts)}]


class CuaPlanner:
    """流式规划器：stream_fn(messages) -> str | Iterator[str]；可选 OpenAI 兼容 SSE 端点。"""

    def __init__(self, config: PlannerConfig | None = None, *,
                 stream_fn: Callable[[list], object] | None = None,
                 system_prompt: str = SYSTEM_PROMPT):
        self.config = config or PlannerConfig()
        self._stream_fn = stream_fn
        self.system_prompt = system_prompt or SYSTEM_PROMPT

    def active(self) -> bool:
        if self._stream_fn is not None:
            return callable(self._stream_fn)
        return self.config.configured

    def _http_stream(self, messages: list) -> Iterator[str]:
        if not self.config.configured:
            return
        payload = json.dumps({
            "model": self.config.model, "messages": messages, "stream": True,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream"}
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        req = urllib.request.Request(
            self.config.url, data=payload, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    choices = obj.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    delta = choices[0].get("delta") or {}
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        yield content
        except Exception:
            return

    def stream_raw(self, task_goal: str, *, frame_summary: str = "",
                   history: list | None = None, frame_id: str = "",
                   cancel_check=None) -> Iterator[str]:
        if not self.active():
            return
        messages = build_messages(
            task_goal, frame_summary=frame_summary, history=history,
            frame_id=frame_id, system_prompt=self.system_prompt)
        fn = self._stream_fn if self._stream_fn is not None else self._http_stream
        try:
            result = fn(messages)
        except Exception:
            return
        if isinstance(result, str):
            if result:
                yield result
            return
        try:
            for chunk in result:
                if cancel_check is not None and cancel_check():
                    return
                if isinstance(chunk, str) and chunk:
                    yield chunk
        except Exception:
            return

    def commands(self, task_goal: str, *, frame_summary: str = "",
                 history: list | None = None, frame_id: str = "",
                 cancel_check=None) -> Iterator[ParsedCommand]:
        parser = CommandStreamParser()
        for chunk in self.stream_raw(
                task_goal, frame_summary=frame_summary, history=history,
                frame_id=frame_id, cancel_check=cancel_check):
            if cancel_check is not None and cancel_check():
                return
            for cmd in parser.feed(chunk):
                yield cmd
