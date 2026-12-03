"""
系统事件总线 (SystemBus)

进程内发布订阅总线,用于系统级事件流转(执行→审计→记忆)。
借鉴 Codex 版 Foxclaw 的 SystemBus,提升为本项目的全局事件中枢。

与 HarnessEventBus 的区别:HarnessEventBus 局限于单个 Agent 的 Harness 内部;
SystemBus 是系统级的,跨 Agent / 跨模块,且保留事件历史供审计回放。
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class BusMessage:
    channel: str
    payload: dict
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {"channel": self.channel, "payload": self.payload, "ts": self.ts}


class SystemBus:
    """System-level publish/subscribe bus.

    SystemBus is a thin facade over EventSpine: system events and harness events
    share one spine and one WebSocket projection. Consumers use publish/subscribe/
    history with Event objects exposing .channel/.payload/.to_dict().

    subscribe/history accept an ``exact`` flag:
      · exact=False (default): prefix matching. Subscribing to "execution.completed"
        also receives "execution.completed.extra" if such an event is emitted.
      · exact=True: only events whose topic matches exactly are delivered.
    """

    def __init__(self, history_limit: int = 500, spine=None):
        if spine is None:
            from ..kernel.spine import EventSpine
            spine = EventSpine(history_limit=history_limit)
        self.spine = spine

    def subscribe(self, channel: str, handler: Callable, exact: bool = False):
        """订阅 channel。

        exact=False(默认):前缀匹配。subscribe("execution") 收到
            execution.completed / execution.failed 等。
        exact=True:精确匹配。subscribe("execution.completed", exact=True)
            只收到 topic 完全等于 "execution.completed" 的事件。
        """
        if exact:
            def _exact_handler(msg):
                if getattr(msg, "topic", None) == channel:
                    handler(msg)
            self.spine.subscribe(channel, _exact_handler)
        else:
            self.spine.subscribe(channel, handler)

    def publish(self, channel: str, payload: dict):
        return self.spine.publish(channel, payload, source="system_bus")

    def history(self, channel: str | None = None, limit: int = 50,
                exact: bool = False) -> list:
        """历史事件(dict 列表)。exact=True 时只返回 topic 完全匹配的事件
        (默认前缀匹配,与 EventSpine 原生一致)。"""
        events = self.spine.history(channel, limit)
        if exact and channel:
            events = [e for e in events
                      if (e.get("topic") or e.get("channel")) == channel]
        return events
