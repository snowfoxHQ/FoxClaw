"""执行期任务上下文:当前 TaskContext 的 contextvar 真源。"""
from __future__ import annotations

import contextvars


_active_tc: contextvars.ContextVar = contextvars.ContextVar(
    "foxclaw_active_task_context", default=None)
