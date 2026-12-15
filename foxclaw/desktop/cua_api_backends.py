"""具体 CUA 后端：本地 Qwen-UI-Agent（兜底/离线）+ 闭源 API（Claude/GPT/Gemini）。

后端只调用注入的 model_caller（真实为 ModelRouter.complete，签名兼容
complete(system, messages, images=None)->str），把模型输出解析成统一动作。
闭源后端发送截图前强制走遮罩；遮罩失败或未开启数据外发 opt-in 时 refuse，
不把未遮罩截图静默发往第三方。
"""
from __future__ import annotations

import json
import os
import re

from .cua_backends import (
    BackendMeta, CuaAction, normalize_actions, TIER_LOCAL, TIER_STANDARD, TIER_STRONGEST,
)
from .cua_mask import mask_sensitive_regions

_SYSTEM_PROMPT = (
    "你是桌面操控决策器。根据截图和任务，输出下一步 GUI 动作，严格为 JSON 数组。"
    "每个元素形如 {\"action\": \"click|type|key|scroll|hotkey|wait\", "
    "\"x\":int,\"y\":int,\"text\":str,\"dy\":int,\"keys\":[str]}。"
    "只输出 JSON，不要解释。危险动作（付款/删除/提交）交给上级确认，不在输出中执行。"
)

_JSON_ARRAY = re.compile(r"\[.*\]", re.S)


def _extract_actions(text: str) -> list[dict]:
    """从模型文本里抽 JSON 数组；容错但不猜测非 JSON 内容。"""
    if not text:
        return []
    m = _JSON_ARRAY.search(text)
    raw = m.group(0) if m else text.strip()
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("actions") or []
    return data if isinstance(data, list) else []


class ModelCuaBackend:
    """通用后端：model_caller + name/meta + 是否外发截图。"""

    def __init__(self, meta: BackendMeta, model_caller, model: str = "",
                 *, allow_cloud: bool = False, sensitive_regions: list | None = None):
        self.meta = meta
        self._caller = model_caller
        self._model = model
        self._allow_cloud = bool(allow_cloud)
        self._regions = sensitive_regions or []

    def decide(self, screenshot_b64: str, task_goal: str,
               history: list | None = None) -> list[CuaAction]:
        if not callable(self._caller):
            return []
        frame = screenshot_b64
        if not self.meta.local:
            if not self._allow_cloud:
                return []  # 用户未 opt-in 数据出设备：拒绝发送
            masked = mask_sensitive_regions(frame, self._regions)
            if not masked.get("masked"):
                return []  # 遮罩失败 fail-closed
            frame = masked["image"]
        images = [{"media_type": "image/png", "data": frame}] if frame else []
        try:
            text = self._caller(_SYSTEM_PROMPT,
                                [{"role": "user", "content": str(task_goal or "")}],
                                images=images)
        except Exception:
            return []
        return normalize_actions(_extract_actions(text))


def build_backend(name: str, model_caller, *, model: str = "",
                  allow_cloud: bool | None = None,
                  sensitive_regions: list | None = None) -> ModelCuaBackend | None:
    """按名构造后端；未知名返回 None（fail-closed）。

    allow_cloud=None 时读 FOXCLAW_CUA_ALLOW_CLOUD（默认关）；本地后端忽略该开关。
    """
    specs = {
        "local": BackendMeta("local", "local", "local", True, TIER_LOCAL, "qwen-ui-agent"),
        "claude-cua": BackendMeta("claude-cua", "https://api.anthropic.com", "us", False,
                                  TIER_STRONGEST, "claude-opus-4.8"),
        "gpt-cua": BackendMeta("gpt-cua", "https://api.openai.com", "us", False,
                               TIER_STRONGEST, "gpt-5.6"),
        "gemini-cua": BackendMeta("gemini-cua", "https://generativelanguage.googleapis.com",
                                  "us", False, TIER_STRONGEST, "gemini-3.1-pro"),
    }
    meta = specs.get(str(name or ""))
    if meta is None:
        return None
    cloud = (str(os.environ.get("FOXCLAW_CUA_ALLOW_CLOUD", "")).strip().lower()
             in ("1", "true", "yes", "on")) if allow_cloud is None else allow_cloud
    return ModelCuaBackend(meta, model_caller, model or meta.version,
                           allow_cloud=cloud, sensitive_regions=sensitive_regions)


def default_registry(model_caller, *, allow_cloud: bool | None = None,
                     sensitive_regions: list | None = None):
    """默认注册表：始终含本地后端；闭源后端仅在显式 allow_cloud 时加入。"""
    from .cua_backends import BackendRegistry
    reg = BackendRegistry()
    reg.register(build_backend("local", model_caller, allow_cloud=False,
                               sensitive_regions=sensitive_regions))
    cloud = (str(os.environ.get("FOXCLAW_CUA_ALLOW_CLOUD", "")).strip().lower()
             in ("1", "true", "yes", "on")) if allow_cloud is None else allow_cloud
    if cloud:
        for name in ("claude-cua", "gpt-cua", "gemini-cua"):
            b = build_backend(name, model_caller, allow_cloud=True,
                              sensitive_regions=sensitive_regions)
            if b is not None:
                reg.register(b)
    return reg
