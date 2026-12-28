"""具体 CUA 后端：本地 Qwen-UI-Agent（兜底/离线）+ 云端视觉 API（海外/国内）。

后端只调用注入的 model_caller（真实为 ModelRouter.complete，签名兼容
complete(system, messages, images=None[, model])->str），把模型输出解析成统一动作。
云端后端发送截图前强制走遮罩；遮罩失败或未开启数据外发 opt-in 时 refuse，
不把未遮罩截图静默发往第三方。
"""
from __future__ import annotations

import inspect
import json
import os
import re

from .cua_backends import (
    BackendMeta, CuaAction, normalize_actions, TIER_LOCAL, TIER_STRONGEST,
)
from .cua_mask import (
    auto_sensitive_regions, mask_sensitive_regions, merge_regions, minimal_disclosure,
)
from ..core.injection_guard import wrap_untrusted

_MAX_TEXT_CONTEXT = 2400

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


def _text_observation_summary(raws) -> str:
    """把 UIA 元素树 + OCR 文本压成有界文本上下文；空/不可用时返回空串以回退截图。"""
    if not isinstance(raws, dict):
        return ""
    from .state_delta import stable_ref

    parts = []
    uia = raws.get("uia")
    if isinstance(uia, dict) and uia.get("ok"):
        for e in (uia.get("elements") or [])[:60]:
            if not isinstance(e, dict):
                continue
            parts.append("#{} {} {} {} [{}]".format(
                e.get("index", ""), e.get("type", ""),
                str(e.get("name", "") or "")[:80],
                str(e.get("value", "") or "")[:40], stable_ref("uia", e)))
    ocr = raws.get("ocr")
    if isinstance(ocr, dict) and ocr.get("ok"):
        txt = str(ocr.get("text", "") or "")[:1200]
        if txt:
            parts.append("OCR:\n" + txt)
    return "\n".join(parts)[:_MAX_TEXT_CONTEXT]


class ModelCuaBackend:
    """通用后端：model_caller + name/meta + 是否外发截图。"""

    def __init__(self, meta: BackendMeta, model_caller, model: str = "",
                 *, allow_cloud: bool = False, sensitive_regions: list | None = None,
                 text_first: bool = False, observe_text=None, observe_uia=None):
        self.meta = meta
        self._caller = model_caller
        self._model = model
        try:
            params = inspect.signature(model_caller).parameters
            self._caller_takes_model = (
                "model" in params or any(p.kind == p.VAR_KEYWORD
                                         for p in params.values()))
        except (TypeError, ValueError):
            self._caller_takes_model = False
        self._allow_cloud = bool(allow_cloud)
        self._regions = sensitive_regions or []
        self._text_first = bool(text_first)
        self._observe_text = observe_text
        self._observe_uia = observe_uia

    def _auto_regions(self) -> list[dict]:
        """UIA 自动敏感区域（密码/验证码/支付/密钥输入框）；默认开，可显式关闭。"""
        raw_toggle = os.environ.get("FOXCLAW_CUA_AUTO_MASK", "1").strip().lower()
        if raw_toggle in ("0", "false", "no", "off"):
            return []
        source = self._observe_uia if callable(self._observe_uia) else self._observe_text
        if not callable(source):
            return []
        try:
            data = source()
        except Exception:
            return []
        tree = data.get("uia") if isinstance(data, dict) and "uia" in data else data
        return auto_sensitive_regions(tree)

    def decide(self, screenshot_b64: str, task_goal: str,
               history: list | None = None) -> list[CuaAction]:
        if not callable(self._caller):
            return []
        # 文本优先仅允许本地后端；云端后端始终走显式 opt-in + 遮罩后的截图路径。
        text_context = ""
        if self._text_first and self.meta.local and callable(self._observe_text):
            try:
                text_context = _text_observation_summary(self._observe_text())
            except Exception:
                text_context = ""
        if text_context:
            images = []
            content = str(task_goal or "") + "\n\n" + wrap_untrusted(
                text_context, source="uia")
        else:
            frame = screenshot_b64
            if not self.meta.local:
                if not self._allow_cloud:
                    return []  # 用户未 opt-in 数据出设备：拒绝发送
                regions = merge_regions(self._regions, self._auto_regions())
                use_minimal = any(
                    isinstance(r, dict) and r.get("action") in ("keep", "abstract", "redact")
                    for r in regions)
                masked = (minimal_disclosure(frame, regions) if use_minimal
                          else mask_sensitive_regions(frame, regions))
                if not masked.get("masked"):
                    return []  # 遮罩失败 fail-closed
                frame = masked["image"]
            images = [{"media_type": "image/png", "data": frame}] if frame else []
            content = str(task_goal or "")
        try:
            kwargs = {"images": images}
            if self._caller_takes_model and self._model and not self.meta.local:
                kwargs["model"] = self._model
            text = self._caller(_SYSTEM_PROMPT,
                                [{"role": "user", "content": content}],
                                **kwargs)
        except Exception:
            return []
        return normalize_actions(_extract_actions(text))


def build_backend(name: str, model_caller, *, model: str = "",
                  allow_cloud: bool | None = None,
                  sensitive_regions: list | None = None,
                  text_first: bool | None = None,
                  observe_text=None, observe_uia=None) -> ModelCuaBackend | None:
    """按名构造后端；未知名返回 None（fail-closed）。

    allow_cloud=None 时读 FOXCLAW_CUA_ALLOW_CLOUD（默认关）；本地后端忽略该开关。
    observe_uia 供云端发送前本地自动识别敏感输入区域（不读取输入值）。
    """
    specs = {
        "local": BackendMeta("local", "local", "local", True, TIER_LOCAL, "qwen-ui-agent"),
        "claude-cua": BackendMeta("claude-cua", "https://api.anthropic.com", "us", False,
                                  TIER_STRONGEST, "claude-opus-4.8"),
        "gpt-cua": BackendMeta("gpt-cua", "https://api.openai.com", "us", False,
                               TIER_STRONGEST, "gpt-5.6"),
        "gemini-cua": BackendMeta("gemini-cua", "https://generativelanguage.googleapis.com",
                                  "us", False, TIER_STRONGEST, "gemini-3.1-pro"),
        "deepseek-cua": BackendMeta("deepseek-cua", "https://api.deepseek.com", "cn", False,
                                    TIER_STRONGEST, "deepseek-chat"),
        "qwen-cua": BackendMeta("qwen-cua", "https://dashscope.aliyuncs.com", "cn", False,
                                TIER_STRONGEST, "qwen3.7-plus"),
        "glm-cua": BackendMeta("glm-cua", "https://open.bigmodel.cn", "cn", False,
                               TIER_STRONGEST, "glm-5.3-flash"),
        "kimi-cua": BackendMeta("kimi-cua", "https://api.moonshot.cn", "cn", False,
                                TIER_STRONGEST, "kimi-k2.6"),
        "minimax-cua": BackendMeta("minimax-cua", "https://api.minimaxi.com", "cn", False,
                                   TIER_STRONGEST, "MiniMax-M4"),
        "custom-cua": BackendMeta("custom-cua", "openai-compatible", "custom", False,
                                  TIER_STRONGEST, ""),
    }
    meta = specs.get(str(name or ""))
    if meta is None:
        return None
    cloud = (str(os.environ.get("FOXCLAW_CUA_ALLOW_CLOUD", "")).strip().lower()
             in ("1", "true", "yes", "on")) if allow_cloud is None else allow_cloud
    tf = (str(os.environ.get("FOXCLAW_CUA_TEXT_FIRST", "")).strip().lower()
          in ("1", "true", "yes", "on")) if text_first is None else text_first
    return ModelCuaBackend(meta, model_caller, model or meta.version,
                           allow_cloud=cloud, sensitive_regions=sensitive_regions,
                           text_first=tf, observe_text=observe_text,
                           observe_uia=observe_uia)


_PROVIDER_BACKENDS = {
    "anthropic": "claude-cua",
    "openai": "gpt-cua",
    "google": "gemini-cua",
    "deepseek": "deepseek-cua",
    "qwen": "qwen-cua",
    "glm": "glm-cua",
    "kimi": "kimi-cua",
    "minimax": "minimax-cua",
    "generic": "custom-cua",
    "custom": "custom-cua",
}


def cloud_backend_for_provider(provider: str | None) -> str:
    """把 ModelRouter provider 映射到 CUA 云端后端名；无匹配返回空串。"""
    return _PROVIDER_BACKENDS.get(str(provider or "").strip().lower(), "")


def default_registry(model_caller, *, allow_cloud: bool | None = None,
                     sensitive_regions: list | None = None,
                     text_first: bool | None = None, observe_text=None,
                     observe_uia=None, provider: str | None = None,
                     backend_model: str = ""):
    """默认注册表：未指定 provider 时含本地后端；云端后端仅在显式 allow_cloud 时加入。

    传入 provider 时只注册当前模型 provider 对应的后端（本地与云端二选一），
    避免调用错模型却记成别家后端；本地后端只在 provider 为空/local/stub 时挂载。
    backend_model 可覆盖云端后端模型名（如 qwen-cua 用 qwen3-vl-plus）。
    """
    from .cua_backends import BackendRegistry
    reg = BackendRegistry()
    prov = (str(provider).strip().lower() if provider is not None else None)
    local_ok = prov is None or prov in ("", "local", "stub")
    if local_ok:
        reg.register(build_backend("local", model_caller, allow_cloud=False,
                                   sensitive_regions=sensitive_regions,
                                   text_first=text_first, observe_text=observe_text,
                                   observe_uia=observe_uia))
    cloud = (str(os.environ.get("FOXCLAW_CUA_ALLOW_CLOUD", "")).strip().lower()
             in ("1", "true", "yes", "on")) if allow_cloud is None else allow_cloud
    if cloud:
        if prov is not None:
            mapped = cloud_backend_for_provider(prov)
            names = (mapped,) if mapped else ()
        else:
            names = ("claude-cua", "gpt-cua", "gemini-cua")
        for name in names:
            b = build_backend(name, model_caller, model=backend_model,
                              allow_cloud=True,
                              sensitive_regions=sensitive_regions,
                              text_first=text_first, observe_text=observe_text,
                              observe_uia=observe_uia)
            if b is not None:
                reg.register(b)
    return reg
