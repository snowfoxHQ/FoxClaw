"""任务级共享黑板发布器:写入前过 shared_write 闸门。"""
from __future__ import annotations

from .shared_write import guard_shared_write


class SharedBlackboard:
    def __init__(self, backend, task_context, agent_id: str, tags=None):
        self.backend = backend
        self.tc = task_context
        self.agent_id = agent_id
        self.tags = list(tags or ("parallel",))

    def publish(self, key: str, value, source: str = "") -> dict:
        tags = list(self.tags)
        guard_shared_write(
            self.backend, self.agent_id, f"{key}:{str(value)[:200]}",
            memory_type="blackboard", tags=tags)
        return self.tc.publish_blackboard(key, value, source=source or self.agent_id)

    def read(self, key: str | None = None) -> list:
        return self.tc.read_blackboard(key)
