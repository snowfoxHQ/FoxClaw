"""
Foxclaw — 多模型路由(Model Router)
体现 Foxclaw 的核心架构哲学:认知层与 LLM 解耦,大模型只是可替换的文本生成器。
所有 Agent 通过 Router 调模型,换模型不影响 ThoughtChain / Harness / 领域内核。

支持的 provider:
  - anthropic   Claude       (ANTHROPIC_API_KEY)
  - openai      GPT          (OPENAI_API_KEY)
  - deepseek    DeepSeek     (DEEPSEEK_API_KEY,OpenAI 兼容接口;界面推荐)
  - google      Gemini       (GOOGLE_API_KEY)
  - qwen        通义千问      (DASHSCOPE_API_KEY,OpenAI 兼容接口)
  - local       本地模型      (LOCAL_LLM_BASE,如 Ollama / vLLM,OpenAI 兼容)
  - stub        无 key 降级    (始终可用,保证系统可独立运行)

每个 provider 用各自 SDK,但对外暴露统一的 complete(system, messages) 接口。
"""

import os
import json
import threading
import re as _re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .content_guard import StreamFilter
from .call_status import (
    CallStatus, DEGRADED, FALLBACK, REAL, STUB, UNSUPPORTED,
)


def normalize_base_url(url: str) -> str:
    """把用户填的 BASE URL 收拾成 SDK 可直接用的形式(带 scheme + 至少一段 path)。

    非法输入抛 ``ValueError``(空串 / 非 http(s) / 解析失败)。
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("BASE URL 不能为空")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except Exception as e:                      # pragma: no cover - urlsplit 极少抛
        raise ValueError(f"BASE URL 解析失败: {e}")
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("BASE URL 必须以 http:// 或 https:// 开头")
    if not parts.netloc:
        raise ValueError("BASE URL 缺少主机名(例:https://api.deepseek.com/v1)")
    path = (parts.path or "").rstrip("/")
    if not path:
        path = "/v1"
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, parts.query, ""))


_THINK_RE = _re.compile("<" + "think" + ">.*?</" + "think" + ">", _re.DOTALL)
_EXTRA_THINK_RE = _re.compile(r"<(reasoning|reflection|reflexion)>.*?</\1>", _re.DOTALL)


def _strip_think(s: str) -> str:
    """One-shot:整段(非流式)剥离 think 块 / reasoning 块等。"""
    if not s:
        return s
    s = _THINK_RE.sub("", s)
    s = _EXTRA_THINK_RE.sub("", s)
    return s.lstrip()


class _ThinkStripper:
    """Stateful:逐 chunk 喂入,返回**可以 yield 给用户**的部分;跨 chunk 状态保留,
    直到 think 块完整闭合,中间内容丢弃。

    为什么 stateful:模型流式可能在 chunk 边界切碎 think 标签(比如把 OPEN_TAG
    切到下个 chunk),若不在 LLM 咽喉处做跨 chunk 跟踪,部分 think 内容会泄露到
    前端 / 落库记忆 / SSE 流量。"""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self):
        self._in_think = False
        self._buf = ""

    def feed(self, chunk: str) -> str:
        """输入新 chunk,返回可 yield 部分(已剥离 think 块)。"""
        return self.feed_events(chunk)[0]

    def feed_events(self, chunk: str) -> tuple[str, str]:
        """输入新 chunk,返回 (可见正文, 推理文本)。

        可见正文与 `feed` 逐字一致(think 块一律不进正文);推理文本是刚闭合的
        think 块内容,由上层作为独立 SSE `thinking` 事件送前端折叠展示——**正文仍净化**,
        思考过程保留，用户可看到推理。
        """
        if not chunk:
            return "", ""
        out: list[str] = []
        think: list[str] = []
        text = self._buf + chunk
        self._buf = ""
        i = 0
        n = len(text)
        while i < n:
            if self._in_think:
                end = text.find(self._CLOSE_TAG, i)
                if end == -1:
                    self._buf = text[i:]
                    return "".join(out), "".join(think)
                think.append(text[i:end])
                i = end + len(self._CLOSE_TAG)
                self._in_think = False
                continue
            else:
                start = text.find(self._OPEN_TAG, i)
                if start == -1:
                    last_lt = text.rfind("<", i)
                    if last_lt == -1:
                        out.append(text[i:])
                        return "".join(out), "".join(think)
                    out.append(text[i:last_lt])
                    self._buf = text[last_lt:]
                    return "".join(out), "".join(think)
                out.append(text[i:start])
                i = start + len(self._OPEN_TAG)
                self._in_think = True
        return "".join(out), "".join(think)


DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-4-20250514",
    "openai":    "gpt-4o",
    "deepseek":  "deepseek-chat",
    "google":    "gemini-1.5-pro",
    "qwen":      "qwen-plus",
    "local":     "llama3",
    "minimax":   "MiniMax-Text-01",
    "generic":   "",
}

TIER_MODELS = {
    "anthropic": {"fast": "claude-haiku-4-20250514", "smart": DEFAULT_MODELS["anthropic"]},
    "deepseek":  {"fast": "deepseek-chat",           "smart": "deepseek-reasoner"},
    "openai":    {"fast": "gpt-4o-mini",             "smart": "gpt-4o"},
    "qwen":      {"fast": "qwen-turbo",              "smart": "qwen-plus"},
}

_SMART_HINTS = _re.compile(
    r"分析|规划|报告|方案|评估|深度|论证|拆解|设计|策略|analyz|plan|report|design|strateg|reason")


def _route_tier(agent_id: str, messages: list) -> str:
    """任务→模型档:supervisor 分诊→fast;含复杂词或长任务→smart;否则 fast。"""
    default = os.environ.get("FOXCLAW_ROUTE_DEFAULT_TIER", "smart").strip().lower()
    if agent_id == "supervisor":
        return "fast"
    text = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            text = str(m.get("content") or ""); break
    if _SMART_HINTS.search(text) or len(text) > 200:
        return "smart"
    return "fast" if text else (default if default in ("fast", "smart") else "smart")


def _tier_model(provider: str, tier: str) -> str:
    t = TIER_MODELS.get(provider)
    if t and t.get(tier):
        return t[tier]
    return DEFAULT_MODELS.get(provider, "")

PROVIDER_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai":    "OPENAI_API_KEY",
    "deepseek":  "DEEPSEEK_API_KEY",
    "google":    "GOOGLE_API_KEY",
    "qwen":      "DASHSCOPE_API_KEY",
    "local":     "LOCAL_LLM_BASE",
    "minimax":   "MINIMAX_API_KEY",
    "generic":   "LLM_API_KEY",
}

# /T01 收尾:preset 收编成功后从 os.environ 擦除的明文 key 变量
_PRESET_KEY_ENVS = {
    "openai":   ("OPENAI_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "qwen":     ("DASHSCOPE_API_KEY",),
    "minimax":  ("MINIMAX_API_KEY",),
    "generic":  ("LLM_API_KEY", "GENERIC_LLM_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google":   ("GOOGLE_API_KEY",),
}


def _preset_mirrored(p: str) -> bool:
    """该 preset provider 的 key 是否已收编进 Broker(env 擦除后探测仍要可见)。"""
    if p not in _PRESET_KEY_ENVS:
        return False
    try:
        from ..security import broker_runtime
        return broker_runtime.preset_mirrored(p)
    except Exception:
        return False


def _chunk_text(text, size: int = 8):
    """把文本切成小块逐个 yield(stub/降级时模拟流式,按字符定长,兼容中英)。"""
    text = str(text or "")
    for i in range(0, len(text), size):
        yield text[i:i + size]


import random as _rnd   # noqa: E402  (供下方 _backoff_delay 与冷却抖动使用)
from . import settings

_COOLDOWN_BASE = float(settings.get_float("FOXCLAW_LLM_COOLDOWN"))


def _fill_status(status: "CallStatus | None", state: str, provider: str = "",
                 error: str = "", partial: bool = False) -> None:
    """填充调用状态(status=None 时是 no-op,旧调用方零影响)。"""
    if status is None:
        return
    status.state = state
    if provider:
        status.provider = provider
    if error:
        status.error = error
    if partial:
        status.partial = True


def _backoff_delay(attempt: int, base: float = 0.5, cap: float = 8.0) -> float:
    """第 attempt 次失败后、换下一个 provider 前的等待秒数:指数退避 + 全抖动。

    attempt 从 0 起计。返回 [0, min(cap, base*2^attempt)] 上的均匀随机值。
    """
    return _rnd.uniform(0.0, min(cap, base * (2 ** max(0, attempt))))


class ModelRouter:
    """统一模型路由。Agent 只认 router.complete(),不关心背后是哪家模型。"""

    def __init__(self, provider: str | None = None, model: str | None = None):
        self.provider = provider or self._auto_detect()
        _env_model = os.environ.get("LLM_MODEL", "").strip()
        self._locked_model: str | None = model or _env_model or ""
        self.model = self._locked_model or DEFAULT_MODELS.get(self.provider, "")
        self._client: Any = None
        self._clients: dict[str, Any] = {}
        self._client_lock = threading.Lock()
        self._cooldown: dict[str, float] = {}
        self.fallback_reason = ""
        self.meter: Any = None
        self.auditor: Any = None
        self.degraded: bool = False
        self.degraded_reason: str = ""
        self._selection_mtime: float = 0.0
        self._init_client()

    @staticmethod
    def _auto_detect() -> str:
        """选择 provider:优先 LLM_PROVIDER 显式指定,否则按优先级探测已配 key 的。"""
        forced = (os.environ.get("LLM_PROVIDER", "")
                  or os.environ.get("FOXCLAW_PROVIDER", "")).strip().lower()
        if forced and forced in PROVIDER_ENV:
            return forced
        for p in ["anthropic", "openai", "deepseek", "google", "qwen", "local", "minimax", "generic"]:
            if os.environ.get(PROVIDER_ENV[p]) or _preset_mirrored(p):
                return p
        return "stub"

    @property
    def active(self) -> str:
        return self.provider

    @property
    def provider_state(self) -> str:
        """三态:READY / UNCONFIGURED / INIT_FAILED。

        区分「从未配置」(UNCONFIGURED,Stub 合理)与「显式指定但初始化失败」
        (INIT_FAILED,必须走 fallback 链,全败 → DEGRADED,不得伪装成 Stub)。
        """
        if self.provider == "stub":
            return "UNCONFIGURED"
        return "READY" if self._client is not None else "INIT_FAILED"

    @property
    def is_stub(self) -> bool:
        """仅 UNCONFIGURED 为真。INIT_FAILED 不再算 stub —— 它会进 fallback 链。"""
        return self.provider_state == "UNCONFIGURED"

    def _build_client(self, p: str, model: str | None = None):
        """构造某 provider 的客户端(供 active 初始化 + fallback 懒建复用)。
        返回 (client_or_None, reason)。SDK 缺/无 key → (None, 原因)。"""
        try:
            if p == "anthropic":
                import anthropic
                # 协议扩展:anthropic 经 Broker 收编(x-api-key 头族)——
                # SDK 指向回环代理且仅持会话令牌(SDK 本就发 x-api-key 头,
                # 代理按登记的 auth style 注入真凭证);成功后擦明文 env,
                # 失败 fail-closed(),不回退进程内明文 key。
                from ..security import broker_runtime
                if broker_runtime.broker_enabled():
                    if not (os.environ.get("ANTHROPIC_API_KEY") or _preset_mirrored(p)):
                        return None, "未配置 ANTHROPIC_API_KEY"
                    try:
                        endpoint = broker_runtime.ensure_preset_upstream(p)
                    except Exception as e:
                        return None, f"preset 凭证收编失败(fail-closed): {e}"
                    os.environ.pop("ANTHROPIC_API_KEY", None)
                    try:
                        return (anthropic.Anthropic(api_key=endpoint["api_key"],
                                                    base_url=endpoint["base_url"],
                                                    timeout=30.0, max_retries=2), "")
                    except Exception as e:
                        return None, f"构造 client 失败: {e}"
                key = os.environ.get("ANTHROPIC_API_KEY")
                return (anthropic.Anthropic(api_key=key, timeout=30.0) if key else None,
                        "" if key else "未配置 ANTHROPIC_API_KEY")
            elif p in ("openai", "deepseek", "qwen", "local", "minimax", "generic"):
                try:
                    from openai import OpenAI
                except ImportError:
                    return None, "需安装 openai 库(pip install openai)"
                extra = {}
                if p == "openai":
                    key = os.environ.get("OPENAI_API_KEY"); base = None
                elif p == "deepseek":
                    key = os.environ.get("DEEPSEEK_API_KEY"); base = "https://api.deepseek.com/v1"
                elif p == "qwen":
                    key = os.environ.get("DASHSCOPE_API_KEY")
                    base = "https://dashscope.aliyuncs.com/compatible-mode/v1"
                elif p == "local":
                    key = os.environ.get("LOCAL_LLM_KEY", "local")
                    base = os.environ.get("LOCAL_LLM_BASE", "http://localhost:11434/v1")
                elif p == "minimax":
                    key = os.environ.get("MINIMAX_API_KEY")
                    base = os.environ.get("MINIMAX_BASE_URL", "https://api.minimaxi.com/v1")
                    group_id = os.environ.get("MINIMAX_GROUP_ID", "").strip()
                    if group_id:
                        extra = {"MiniMax-Group-Id": group_id}
                else:
                    key = os.environ.get("LLM_API_KEY") or os.environ.get("GENERIC_LLM_API_KEY")
                    base = os.environ.get("LLM_BASE_URL") or os.environ.get("GENERIC_LLM_BASE_URL")
                    raw = os.environ.get("LLM_EXTRA_HEADERS", "").strip() \
                          or os.environ.get("GENERIC_LLM_EXTRA_HEADERS", "").strip()
                    if raw:
                        import json as _json
                        try:
                            parsed = _json.loads(raw)
                        except Exception as e:
                            return None, f"GENERIC_LLM_EXTRA_HEADERS 不是合法 JSON: {e}"
                        if not isinstance(parsed, dict):
                            return None, "GENERIC_LLM_EXTRA_HEADERS 必须是 JSON object(例: {\"X-Foo\": \"bar\"})"
                        extra = {str(k): str(v) for k, v in parsed.items()}
                if not (key and base):
                    return None, f"未配置 {p} 的 API Key 或 BASE_URL(检查 .env)"
                # /T01 收尾:preset OpenAI 兼容家族经 Broker 收编——env key
                # 镜像进 Vault + 回环代理登记,SDK 仅持会话令牌,成功后擦明文 env。
                # 收编失败 fail-closed(),不回退进程内明文 key。
                if p in ("openai", "deepseek", "qwen", "minimax", "generic"):
                    from ..security import broker_runtime
                    if broker_runtime.broker_enabled():
                        try:
                            endpoint = broker_runtime.ensure_preset_upstream(p)
                        except Exception as e:
                            return None, f"preset 凭证收编失败(fail-closed): {e}"
                        for _env in _PRESET_KEY_ENVS[p]:
                            os.environ.pop(_env, None)
                        try:
                            client = (OpenAI(api_key=endpoint["api_key"],
                                             base_url=endpoint["base_url"],
                                             timeout=30.0, max_retries=2,
                                             default_headers=extra) if extra else
                                      OpenAI(api_key=endpoint["api_key"],
                                             base_url=endpoint["base_url"],
                                             timeout=30.0, max_retries=2))
                        except Exception as e:
                            return None, f"构造 client 失败: {e}"
                        return client, ""
                return (OpenAI(api_key=key, base_url=base, timeout=30.0, max_retries=2,
                               default_headers=extra) if extra else
                        OpenAI(api_key=key, base_url=base, timeout=30.0, max_retries=2),
                        "")
            elif p == "google":
                from ..security import broker_runtime
                if broker_runtime.broker_enabled():
                    # google 走官方 OpenAI 兼容端点(/v1beta/openai)复用现有收编路径:
                    # key 经 IPC 入 Broker Vault,SDK 只持会话令牌,擦除 env 后
                    # 由回环代理注入真 key;收编失败 fail-closed,不回退明文。
                    if not (os.environ.get("GOOGLE_API_KEY") or _preset_mirrored(p)):
                        return None, "未配置 GOOGLE_API_KEY"
                    try:
                        endpoint = broker_runtime.ensure_preset_upstream(p)
                    except Exception as e:
                        return None, f"preset 凭证收编失败(fail-closed): {e}"
                    for _env in _PRESET_KEY_ENVS[p]:
                        os.environ.pop(_env, None)
                    try:
                        from openai import OpenAI
                        client = OpenAI(api_key=endpoint["api_key"],
                                        base_url=endpoint["base_url"],
                                        timeout=30.0, max_retries=2)
                        client._foxclaw_broker_proxy = True
                        return client, ""
                    except Exception as e:
                        return None, f"构造 client 失败: {e}"
                import google.generativeai as genai
                key = os.environ.get("GOOGLE_API_KEY")
                if key:
                    genai.configure(api_key=key)
                    return genai.GenerativeModel(model or self.model or _tier_model(p, "smart")), ""
                return None, "未配置 GOOGLE_API_KEY"
            return None, f"未知 provider: {p}"
        except Exception as e:
            return None, f"初始化失败: {e}"

    def _init_client(self):
        """初始化 active provider 的客户端(降级 stub)。"""
        self._client, self.fallback_reason = self._build_client(self.provider)
        with self._client_lock:
            self._clients[self.provider] = self._client

    def _get_client(self, p: str):
        """取某 provider 客户端(缓存;fallback 时懒建)。"""
        if p == self.provider:
            return self._client
        with self._client_lock:
            if p in self._clients:
                return self._clients[p]
            c, _ = self._build_client(p)
            self._clients[p] = c
            return c

    def _fallback_order(self) -> list:
        """调用顺序:active 优先,再按优先级补上其它已配 key 的 provider。"""
        order = [self.provider]
        for p in ["anthropic", "openai", "deepseek", "google", "qwen", "local", "minimax", "generic"]:
            if p != self.provider and (os.environ.get(PROVIDER_ENV.get(p, ""), "")
                                       or _preset_mirrored(p)):
                order.append(p)
        return order


    def _selection_path(self) -> "Path":
        return Path(os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")) / ".current_model"

    def _custom_models_path(self) -> "Path":
        return Path(os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")) / "custom_models.json"

    def _build_custom_client(self, name: str):
        """从 ``custom_models.json`` 读 + 构造 OpenAI client。
        返回 ``(client_or_None, model, error_str)``。"""
        from . import secrets as _secrets
        p = self._custom_models_path()
        if not p.exists():
            return None, "", "custom_models.json 不存在"
        try:
            models = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            return None, "", f"读 custom_models.json 失败: {e}"
        match = next((m for m in models if m.get("name") == name), None)
        if not match:
            return None, "", f"未找到自定义模型: {name}"
        # 凭证隔离 (模式 A):Broker 启用时聊天走回环凭证代理,
        # key 不进主进程;Broker/代理不可达 → fail-closed(),不回退明文 key。
        from ..security import broker_runtime
        if broker_runtime.broker_enabled():
            try:
                endpoint = broker_runtime.chat_proxy_for(name)
            except Exception as e:
                return None, "", f"聊天凭证代理不可用(fail-closed): {e}"
            try:
                from openai import OpenAI
                client = OpenAI(
                    api_key=endpoint["api_key"],
                    base_url=endpoint["base_url"],
                    timeout=30.0,
                    max_retries=2,
                    default_headers=match.get("extra_headers") or {},
                )
            except Exception as e:
                return None, "", f"构造 client 失败: {e}"
            return client, match.get("model", ""), ""
        key, source = _secrets.load_with_source(name, match.get("api_key_obf", "") or "")
        if not key:
            key = match.get("api_key", "") or ""
            source = _secrets.SRC_PLAINTEXT if key else ""
        if not key:
            return None, "", "API key 为空"
        _secrets.migrate_custom_key(name, key, source, p)
        try:
            base_url = normalize_base_url(match.get("base_url", ""))
        except ValueError as e:
            return None, "", f"BASE URL 非法: {e}"
        try:
            from openai import OpenAI
            client = OpenAI(
                api_key=key,
                base_url=base_url,
                timeout=30.0,
                max_retries=2,
                default_headers=match.get("extra_headers") or {},
            )
        except Exception as e:
            return None, "", f"构造 client 失败: {e}"
        return client, match.get("model", ""), ""

    def _maybe_reload_selection(self):
        """检查 ``.current_model`` 文件;mtime 变更即重建 active client。

        副作用:
          - 文件不存在 → 退回 ``_auto_detect()`` 探测的 provider(与 .env 一致)。
          - ``source=preset`` → 切到对应 provider(``_init_client`` 重建)。
          - ``source=custom`` → 构造 custom OpenAI client,挂到 ``self._clients["custom"]``,
            同步 ``self.provider = "custom"`` / ``self.model``。"""
        p = self._selection_path()
        try:
            mtime = p.stat().st_mtime if p.exists() else 0.0
        except Exception:
            mtime = 0.0
        if mtime == self._selection_mtime:
            return
        self._selection_mtime = mtime
        if not p.exists():
            env_prov = self._auto_detect()
            if env_prov != self.provider:
                self.provider = env_prov
                self._reset_locked_for_provider()
                self._init_client()
            return
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(d, dict):
            return
        src = d.get("source")
        if src == "preset" and d.get("provider"):
            new_prov = d["provider"]
            if new_prov != self.provider:
                self.provider = new_prov
                self._reset_locked_for_provider()
                self._init_client()
        elif src == "custom":
            name = d.get("name", "")
            client, model, err = self._build_custom_client(name)
            if client is not None:
                self.provider = "custom"
                with self._client_lock:
                    self._clients["custom"] = client
                self._client = client
                self.model = model
                self._locked_model = model
                self.fallback_reason = ""
            else:
                import sys as _sys
                print(f"[model_router] 自定义模型构造失败: {err}", file=_sys.stderr)

    def _reset_locked_for_provider(self):
        """切换 provider 时重置 ``_locked_model`` / ``self.model``。

        ``FOXCLAW_MODEL`` 是在配 generic/minimax/custom 时显式设的,不应污染切到
        anthropic/openai/local 等有固定默认的 provider(否则拿 MiniMax-Text-01 去
        ollama 调 → 404)。"""
        _env = os.environ.get("FOXCLAW_MODEL", "").strip()
        if self.provider in ("generic", "minimax", "custom"):
            self._locked_model = _env or None
        else:
            self._locked_model = None
        self.model = self._locked_model or DEFAULT_MODELS.get(self.provider, "")

    def _model_for(self, provider: str, agent_id: str, messages: list) -> str:
        """按任务/Agent 选该 provider 的模型:锁定则用锁定值;否则按档。active provider 支持
        FOXCLAW_MODEL_FAST/SMART env 覆盖。generic 必须显式给 model(.env 任意一个都行)。"""
        if self._locked_model and provider == self.provider:
            return self._locked_model
        tier = _route_tier(agent_id, messages)
        if provider == self.provider:
            if provider == "generic":
                m = (os.environ.get("FOXCLAW_MODEL", "").strip() or
                     os.environ.get("GENERIC_LLM_MODEL", "").strip())
                if m:
                    return m
            env = os.environ.get("FOXCLAW_MODEL_FAST" if tier == "fast" else "FOXCLAW_MODEL_SMART", "").strip()
            if env:
                return env
        return _tier_model(provider, tier)

    @staticmethod
    def _attach_images(provider, messages, images):
        """把图片附到最后一条 user 消息,按 provider 组装多模态 content。
        anthropic → image/base64 block;openai 系 → image_url(data URI)。
        其它 provider(google/未知)不支持 → 原样返回(纯文本降级)。
        messages 的文本仍供 tier 路由/stub/meter 用,故只在 provider 调用点临时组装,不改原列表。"""
        if not images:
            return messages
        msgs = [dict(m) for m in messages]
        idx = next((i for i in range(len(msgs) - 1, -1, -1)
                    if msgs[i].get("role") == "user"), None)
        if idx is None:
            return messages
        text = msgs[idx].get("content")
        if not isinstance(text, str):
            return messages
        blocks: list[dict[str, Any]]
        if provider == "anthropic":
            blocks = [{"type": "text", "text": text}]
            for im in images:
                blocks.append({"type": "image", "source": {
                    "type": "base64",
                    "media_type": im.get("media_type", "image/png"),
                    "data": im.get("data", "")}})
        elif provider in ModelRouter._OPENAI_FAMILY:
            blocks = [{"type": "text", "text": text}]
            for im in images:
                mt = im.get("media_type", "image/png"); d = im.get("data", "")
                blocks.append({"type": "image_url",
                               "image_url": {"url": f"data:{mt};base64,{d}"}})
        else:
            return messages
        msgs[idx]["content"] = blocks
        return msgs

    def _call_provider(self, provider, client, model, system, messages, max_tokens, images=None):
        """同步调一个 provider,返回 (output, usage);失败抛异常(供 fallback)。"""
        if images:
            messages = self._attach_images(provider, messages, images)
        if provider == "anthropic":
            resp = client.messages.create(model=model, max_tokens=max_tokens,
                                          system=system, messages=messages)
            u = getattr(resp, "usage", None)
            usage = ({"input_tokens": getattr(u, "input_tokens", None),
                      "output_tokens": getattr(u, "output_tokens", None)} if u else None)
            return resp.content[0].text, usage
        elif provider in self._OPENAI_FAMILY or getattr(client, "_foxclaw_broker_proxy", False):
            msgs = [{"role": "system", "content": system}] + messages
            resp = client.chat.completions.create(model=model, max_tokens=max_tokens, messages=msgs)
            u = getattr(resp, "usage", None)
            usage = ({"input_tokens": getattr(u, "prompt_tokens", None),
                      "output_tokens": getattr(u, "completion_tokens", None)} if u else None)
            return _strip_think(resp.choices[0].message.content or ""), usage
        elif provider == "google":
            prompt = system + "\n\n" + "\n".join(m["content"] for m in messages)
            return client.generate_content(prompt).text, None
        raise RuntimeError(f"unknown provider {provider}")

    @staticmethod
    def _weekday_cn(dt) -> str:
        return "一二三四五六日"[dt.weekday()]

    def _runtime_context(self) -> str:
        """运行时事实基准 —— 规则化注入到每次 LLM 调用的 system 头部。

        病根:过去"今天几号 / 你是什么模型"靠散落的关键词表(_model_augment / needs_search)
        临时猜,哪坏改哪、彼此打架。规则化解法:在 LLM **唯一咽喉**(complete/stream)统一提供
        一段权威运行时事实,所有 Agent、每次调用自动带上,不再靠关键词触发。
        模型无关:provider/model 取自当前路由配置,换任何模型都自动跟随,不硬编码。"""
        import datetime as _dt
        now = _dt.datetime.now()
        stamp = f"{now:%Y-%m-%d} 周{self._weekday_cn(now)} {now:%H:%M}"
        model = self.model or DEFAULT_MODELS.get(self.provider, self.provider)
        return (
            "【运行时信息(系统实时提供,为权威事实,高于对话历史中任何过时或矛盾的说法)】\n"
            f"- 当前日期时间:{stamp}(用户本地时区)。回答\"今天/现在/日期/几号/星期几\"一律以此为准。\n"
            f"- 你当前实际由 {self.provider} 的「{model}」模型驱动。被问及自身身份/型号时如实回答这个,"
            "绝不要声称是 GPT / Claude / 文心一言 / 云雀 等其它模型。\n\n"
        )

    def _inject_runtime(self, system: str) -> str:
        """把运行时事实基准前置到 system;幂等(已注入则不重复,防 stream→complete 二次注入)。"""
        s = system or ""
        if s.lstrip().startswith("【运行时信息"):
            return system
        return self._runtime_context() + s

    def complete(self, system: str, messages: list, max_tokens: int = 2048,
                 agent_id: str = "", images: list | None = None,
                 status: "CallStatus | None" = None,
                 model: str | None = None,
                 provider_override: str | None = None) -> str:
        """统一文本补全。messages 为 [{role, content}]。images(可选)= [{media_type,data}] 多模态图片。

        所有 LLM 调用的唯一咽喉——token 计量在此进行(若挂了 meter)。
        优先用 API 返回的真实 usage,拿不到则由 meter 离线估算。
        status(可选)= 调用方传入的 CallStatus,本方法负责填终态(PENDING 残留即 bug)。
        model(可选)= 仅对所选 provider 生效的显式模型覆盖(如 CUA 需固定视觉模型)。
        provider_override(可选)= 仅本次调用指定 provider(不回退其它 provider,便于
        CUA 等场景独立使用云端视觉 provider 而不切换主对话模型)。
        """
        self._maybe_reload_selection()
        system = self._inject_runtime(system)
        override = str(provider_override or "").strip().lower()
        if self.is_stub and not override:
            try:
                from .metrics import METRICS
                METRICS.record_llm("stub", True, 0.0)
            except Exception:
                pass
            _fill_status(status, STUB, provider="stub")
            from .tracing import span as _span
            with _span("llm.complete", provider="stub"):
                out = self._filter_output(self._stub(messages))
                self._audit_llm_call(
                    kind="complete", provider="stub", model="stub",
                    agent_id=agent_id, ok=True, ms=0.0,
                    input_hash=self._messages_hash(system, messages),
                    output_hash=self._text_hash(out))
                return out
        import time as _t
        last_err = None
        attempted = 0
        input_hash = self._messages_hash(system, messages)
        _now = _t.monotonic()
        order = ([override] if override else self._fallback_order())
        model_provider = override or self.provider
        for i, provider in enumerate(order):
            if self._cooldown.get(provider, 0) > _now:
                continue
            client = self._get_client(provider)
            if client is None:
                continue
            if status is not None:
                status.attempted.append(provider)
            attempted += 1
            use_model = (str(model).strip() if (model and provider == model_provider)
                         else self._model_for(provider, agent_id, messages))
            _t0 = _t.perf_counter()
            try:
                from .tracing import span as _span
                with _span("llm.complete", provider=provider, model=use_model):
                    if images:
                        output, usage = self._call_provider(provider, client, use_model,
                                                            system, messages, max_tokens, images)
                    else:
                        output, usage = self._call_provider(provider, client, use_model,
                                                            system, messages, max_tokens)
            except Exception as e:
                fail_ms = (_t.perf_counter() - _t0) * 1000.0
                self._rec_llm(provider, False, fail_ms)
                self._audit_llm_call(
                    kind="complete", provider=provider, model=use_model,
                    agent_id=agent_id, ok=False, ms=fail_ms,
                    input_hash=input_hash, failure=type(e).__name__,
                    fallback_index=i)
                self._cooldown[provider] = _t.monotonic() + (
                    _COOLDOWN_BASE * (0.75 + 0.5 * _rnd.random()))
                last_err = e
                if i > 0:
                    _t.sleep(_backoff_delay(i))
                continue
            self._cooldown.pop(provider, None)
            ok_ms = (_t.perf_counter() - _t0) * 1000.0
            self._rec_llm(provider, True, ok_ms)
            token_rec = None
            if output and getattr(self, "meter", None) is not None:
                try:
                    token_rec = self.meter.measure_call(
                        system=system, messages=messages, output=output,
                        provider=provider, model=use_model, agent_id=agent_id, usage=usage)
                except Exception:
                    pass
            self._audit_llm_call(
                kind="complete", provider=provider, model=use_model,
                agent_id=agent_id, ok=bool((output or "").strip()), ms=ok_ms,
                input_hash=input_hash, output_hash=self._text_hash(output),
                token_record=token_rec,
                failure="" if (output or "").strip() else "empty_response",
                fallback_index=i)
            if i > 0:
                self.fallback_reason = f"主 provider 失败,已回退到 {provider}"
            if not (output or "").strip():
                self._mark_degraded(
                    f"provider={provider} model={use_model} 返回空响应"
                    f"(疑似内容过滤或 max_tokens 截断)")
                _fill_status(status, DEGRADED, provider=provider,
                             error=f"空响应(provider={provider})")
                return ("【模型返回为空】本次未获得有效回复,任务未完成。"
                        "可能原因:内容被模型安全策略过滤,或 max_tokens 过小被截断。"
                        "建议:调整提问方式或提高 max_tokens 后重试。")
            _fill_status(status, FALLBACK if i > 0 else REAL, provider=provider)
            return self._filter_output(output)
        if attempted == 0:
            self._audit_llm_call(
                kind="complete", provider="", model="", agent_id=agent_id,
                ok=False, ms=0.0, input_hash=input_hash, failure="no_provider")
        self._mark_degraded(f"全部 provider 调用失败: {last_err}")
        _fill_status(status, DEGRADED,
                     error=f"{type(last_err).__name__}: {last_err}" if last_err else "无可用 provider")
        return (f"【全部模型失败】已尝试 {len(order)} 个 provider 均失败,"
                f"本次任务未完成。最后错误:"
                f"{type(last_err).__name__ if last_err else '未知'}。"
                f"请检查网络与 API Key 配置后重试。")

    @staticmethod
    def _text_hash(text: str) -> str:
        import hashlib
        return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()

    @staticmethod
    def _messages_hash(system: str, messages: list) -> str:
        import hashlib
        try:
            raw = json.dumps(
                {"system": system or "", "messages": messages or []},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                default=str)
        except Exception:
            raw = repr((system, messages))
        return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()

    def _audit_llm_call(self, *, kind: str, provider: str, model: str,
                        agent_id: str, ok: bool, ms: float, input_hash: str,
                        output_hash: str = "", token_record=None,
                        failure: str = "", fallback_index: int = 0) -> None:
        """把每次 LLM 调用(成功/失败/stub)写入治理审计链,关联 trace/输入输出哈希。"""
        auditor = getattr(self, "auditor", None)
        if auditor is None:
            return
        try:
            trace_id = ""
            try:
                from .tracing import current_trace
                tr = current_trace()
                trace_id = str(getattr(tr, "trace_id", "") or "")
            except Exception:
                pass
            detail = {
                "kind": kind,
                "provider": provider or "",
                "model": model or "",
                "agent_id": agent_id or "",
                "ok": bool(ok),
                "duration_ms": round(float(ms or 0.0), 2),
                "input_hash": input_hash,
                "output_hash": output_hash or "",
                "fallback_index": int(fallback_index),
                "failure": failure or "",
                "trace_id": trace_id,
            }
            if token_record is not None:
                detail.update({
                    "input_tokens": int(getattr(token_record, "input_tokens", 0) or 0),
                    "output_tokens": int(getattr(token_record, "output_tokens", 0) or 0),
                    "estimated_tokens": bool(getattr(token_record, "estimated", False)),
                })
            auditor.record(
                layer="llm", actor=agent_id or "router", action="llm_call",
                verdict="success" if ok else "failed",
                reason=(f"{provider or 'none'}/{model or ''}"
                        + (f" {failure}" if failure else ""))[:200],
                detail=detail, correlation_id=trace_id or None)
        except Exception:
            pass

    @staticmethod
    def _rec_llm(provider, ok, ms):
        try:
            from .metrics import METRICS
            METRICS.record_llm(provider, ok, ms)
        except Exception:
            pass

    def _filter_output(self, text: str) -> str:
        """输出端内容闸门的统一入口:命中即整段替换为固定话术,不保留原文片段。"""
        guard = getattr(self, "content_guard", None)
        if guard is None or not guard.enabled():
            return text
        d = guard.sanitize_output(text)
        return d.text if d.blocked else text

    def stream(self, system: str, messages: list, max_tokens: int = 2048,
               agent_id: str = "", stop_event=None, images: list | None = None,
               on_thinking=None, status: "CallStatus | None" = None,
               provider_override: str | None = None):
        """流式文本补全的对外入口:在 `_stream_raw` 之上做输出端内容过滤。

        过滤放在这里而不是各 provider 分支里,是因为流式出口有四五处,
        逐处改容易漏(与 _OPENAI_FAMILY 分散同类的坑)。包装器只需一处。
        """
        raw = self._stream_raw(system, messages, max_tokens, agent_id,
                               stop_event, images, on_thinking, status=status,
                               provider_override=provider_override)
        cg = getattr(self, "content_guard", None)
        if cg is None or not cg.enabled():
            yield from raw
            return
        sf = StreamFilter(cg)
        for piece in raw:
            out = sf.feed(piece)
            if sf.tripped:
                yield sf.finish()
                return
            if out:
                yield out
        tail = sf.finish()
        if tail:
            yield tail

    def _stream_raw(self, system: str, messages: list, max_tokens: int = 2048,
                    agent_id: str = "", stop_event=None, images: list | None = None,
                    on_thinking=None, status: "CallStatus | None" = None,
                    provider_override: str | None = None):
        """流式文本补全:逐块 yield。各 provider 用其流式 API;stub/异常降级分块。
        与 complete() 同为 LLM 咽喉,收尾做 token 计量。images(可选)= 多模态图片。
        stop_event:threading.Event,置位则提前终止(客户端断连时省 token)。
        on_thinking(可选)= 推理增量回调:provider 原生 reasoning(reasoning_content)
        与正文内嵌 <think> 块都从这里出去,作为独立 SSE thinking 事件;正文不受影响。

        故障切换:首个 chunk 前失败 → 按 _fallback_order() 切下一 provider;
        已产出部分内容后失败 → 不切换(前缀已外发无法撤回),标 DEGRADED+partial
        并终止;**不补 Stub 占位文本**——那会把故障伪装成正常回复。"""
        def _stopped():
            return stop_event is not None and stop_event.is_set()
        self._maybe_reload_selection()
        system = self._inject_runtime(system)
        override = str(provider_override or "").strip().lower()
        if self.is_stub and not override:
            try:
                from .metrics import METRICS
                METRICS.record_llm("stub", True, 0.0)
            except Exception:
                pass
            try:
                from .tracing import current_trace
                tr = current_trace()
                if tr is not None:
                    tr.add_span({"name": "llm.stream", "ok": True, "ms": 0.0,
                                 "meta": {"provider": "stub"}})
            except Exception:
                pass
            _fill_status(status, STUB, provider="stub")
            stub_text = self._stub(messages)
            emitted: list = []
            for w in _chunk_text(stub_text):
                if _stopped():
                    if status is not None:
                        status.partial = True
                    self._audit_llm_call(
                        kind="stream", provider="stub", model="stub",
                        agent_id=agent_id, ok=False, ms=0.0,
                        input_hash=self._messages_hash(system, messages),
                        output_hash=self._text_hash("".join(emitted)),
                        failure="user_stopped")
                    return
                emitted.append(w)
                yield w
            self._audit_llm_call(
                kind="stream", provider="stub", model="stub",
                agent_id=agent_id, ok=True, ms=0.0,
                input_hash=self._messages_hash(system, messages),
                output_hash=self._text_hash(stub_text))
            return
        import time as _t
        last_err = None
        attempted = 0
        input_hash = self._messages_hash(system, messages)
        _now = _t.monotonic()
        order = ([override] if override else self._fallback_order())
        for i, provider in enumerate(order):
            if self._cooldown.get(provider, 0) > _now:
                continue
            client = self._get_client(provider)
            if client is None:
                continue
            if status is not None:
                status.attempted.append(provider)
            attempted += 1
            model = self._model_for(provider, agent_id, messages)
            parts = []
            _t0 = _t.perf_counter()

            def _rec(ok, _provider=provider, _model=model, _start=_t0):
                ms = (_t.perf_counter() - _start) * 1000.0
                try:
                    from .metrics import METRICS
                    METRICS.record_llm(_provider, ok, ms)
                except Exception:
                    pass
                try:
                    from .tracing import current_trace
                    tr = current_trace()
                    if tr is not None:
                        tr.add_span({"name": "llm.stream", "ok": ok, "ms": round(ms, 2),
                                     "meta": {"provider": _provider, "model": _model}})
                except Exception:
                    pass
                return ms

            mm = self._attach_images(provider, messages, images) if images else messages
            try:
                yield from self._stream_provider(
                    provider, client, model, system, mm, messages,
                    max_tokens, agent_id, parts, _stopped, on_thinking)
            except Exception as e:
                fail_ms = _rec(False)
                self._audit_llm_call(
                    kind="stream", provider=provider, model=model,
                    agent_id=agent_id, ok=False, ms=fail_ms,
                    input_hash=input_hash,
                    output_hash=self._text_hash("".join(parts)) if parts else "",
                    failure=type(e).__name__, fallback_index=i)
                self._cooldown[provider] = _t.monotonic() + (
                    _COOLDOWN_BASE * (0.75 + 0.5 * _rnd.random()))
                last_err = e
                if parts:
                    # 部分内容已外发,无法静默切换;如实报中断,不伪造完整回复
                    self._mark_degraded(
                        f"stream 中断(已输出 {len(parts)} 块): {type(e).__name__}")
                    _fill_status(status, DEGRADED, provider=provider,
                                 error=f"{type(e).__name__}: {e}", partial=True)
                    yield f"【模型流式中断】{type(e).__name__},本次未获得完整回复。\n"
                    return
                if i > 0:
                    _t.sleep(_backoff_delay(i))
                continue
            if _stopped():
                # 用户主动中断:不属于 provider 故障,但内容不完整不得按真实结果结算
                self._audit_llm_call(
                    kind="stream", provider=provider, model=model,
                    agent_id=agent_id, ok=False,
                    ms=(_t.perf_counter() - _t0) * 1000.0,
                    input_hash=input_hash,
                    output_hash=self._text_hash("".join(parts)) if parts else "",
                    failure="user_stopped", fallback_index=i)
                _fill_status(status, DEGRADED, provider=provider,
                             error="用户中断", partial=bool(parts))
                return
            self._cooldown.pop(provider, None)
            ok_ms = _rec(True)
            _fill_status(status, FALLBACK if i > 0 else REAL, provider=provider)
            if i > 0:
                self.fallback_reason = f"主 provider 失败,已回退到 {provider}"
            output = "".join(parts)
            token_rec = None
            if output and getattr(self, "meter", None) is not None:
                try:
                    token_rec = self.meter.measure_call(
                        system=system, messages=messages, output=output,
                        provider=provider, model=model,
                        agent_id=agent_id, usage=None)
                except Exception:
                    pass
            self._audit_llm_call(
                kind="stream", provider=provider, model=model,
                agent_id=agent_id, ok=bool(output.strip()), ms=ok_ms,
                input_hash=input_hash, output_hash=self._text_hash(output),
                token_record=token_rec,
                failure="" if output.strip() else "empty_response",
                fallback_index=i)
            return
        if attempted == 0:
            self._audit_llm_call(
                kind="stream", provider="", model="", agent_id=agent_id,
                ok=False, ms=0.0, input_hash=input_hash, failure="no_provider")
        self._mark_degraded(f"stream 全部 provider 失败: {last_err}")
        _fill_status(status, DEGRADED,
                     error=f"{type(last_err).__name__}: {last_err}" if last_err else "无可用 provider")
        yield (f"【模型流式失败】已尝试全部 provider 均失败,本次未获得回复。"
               f"最后错误:{type(last_err).__name__ if last_err else '未知'}。\n")

    def _stream_provider(self, provider, client, model, system, mm, messages,
                         max_tokens, agent_id, parts, _stopped, on_thinking):
        """单 provider 流式分支。parts 就地累积原文(用于计量与幂等判断)。"""
        if provider == "anthropic":
            with client.messages.stream(
                    model=model, max_tokens=max_tokens,
                    system=system, messages=mm) as s:
                for t in s.text_stream:
                    if _stopped():
                        return
                    if t:
                        parts.append(t)
                        yield t
        elif provider in self._OPENAI_FAMILY or getattr(client, "_foxclaw_broker_proxy", False):
            msgs = [{"role": "system", "content": system}] + mm
            st = client.chat.completions.create(
                model=model, max_tokens=max_tokens, messages=msgs, stream=True)
            stripper = _ThinkStripper()
            for c in st:
                if _stopped():
                    st.close() if hasattr(st, "close") else None
                    return
                d = c.choices[0].delta.content if c.choices else None
                if c.choices and on_thinking is not None:
                    _delta = c.choices[0].delta
                    _rt = (getattr(_delta, "reasoning_content", None)
                           or getattr(_delta, "reasoning", None))
                    if _rt:
                        on_thinking(_rt)
                if not d:
                    continue
                parts.append(d)
                cleaned, _think_txt = stripper.feed_events(d)
                if _think_txt and on_thinking is not None:
                    on_thinking(_think_txt)
                if cleaned:
                    yield cleaned
        elif provider == "google":
            prompt = system + "\n\n" + "\n".join(m["content"] for m in messages)
            for c in client.generate_content(prompt, stream=True):
                if _stopped():
                    return
                if getattr(c, "text", ""):
                    parts.append(c.text)
                    yield c.text
        else:
            out = self.complete(system, messages, max_tokens, agent_id)
            parts.append(out)
            yield out

    _OPENAI_FAMILY = ("openai", "deepseek", "qwen", "local", "generic", "minimax", "custom")
    _TOOL_PROVIDERS = _OPENAI_FAMILY + ("anthropic",)

    def supports_tools(self) -> bool:
        return (not self.is_stub) and self.provider in self._TOOL_PROVIDERS

    @staticmethod
    def _to_anthropic_tools(tools: list) -> list:
        """OpenAI tools 格式 → Anthropic tools 格式。

        OpenAI:  {type: "function", function: {name, description, parameters}}
        Anthropic:{name, description, input_schema}
        """
        out = []
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if t.get("type") == "function" else t
            if not isinstance(fn, dict):
                continue
            name = fn.get("name")
            if not name:
                continue
            out.append({
                "name": name,
                "description": fn.get("description", "") or "",
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        return out

    @staticmethod
    def _to_anthropic_tool_choice(tool_choice):
        """OpenAI tool_choice → Anthropic tool_choice。
        auto→{type:auto};none→{type:none};required→{type:any};
        {type:function,function:{name}}→{type:tool,name}。"""
        if tool_choice in (None, "auto"):
            return {"type": "auto"}
        if tool_choice == "none":
            return {"type": "none"}
        if tool_choice == "required":
            return {"type": "any"}
        if isinstance(tool_choice, dict):
            fn = tool_choice.get("function") or {}
            name = fn.get("name")
            if name:
                return {"type": "tool", "name": name}
        return {"type": "auto"}

    def call_tools(self, system: str, messages: list, tools: list,
                   tool_choice: str = "auto", max_tokens: int = 1024,
                   agent_id: str = "", status: "CallStatus | None" = None) -> dict:
        """带工具的一次(非流式)LLM 调用。返回归一化结果:
          {supported: bool, text: str,
           tool_calls: [{id, name, args(dict)}],
           assistant_msg: dict}   # provider 原生的 assistant 消息,供多轮回灌时追加
        三态契约:
          supported=False            → UNSUPPORTED(Provider 不支持该能力,不是失败,可回退)
          supported=True + 正常       → REAL
          supported=True + error      → DEGRADED(调用异常;保留失败语义,不回退关键词)
        与 complete/stream 同一咽喉:注入运行时事实基准(否则模型会把日期猜成训练年份)。"""
        system = self._inject_runtime(system)
        if not self.supports_tools():
            _fill_status(status, UNSUPPORTED, provider=self.provider)
            return {"supported": False, "text": "", "tool_calls": [], "assistant_msg": None}
        model = self._model_for(self.provider, agent_id, messages)
        import time as _t
        _t0 = _t.perf_counter()
        try:
            from .tracing import span as _span
            with _span("llm.tools", provider=self.provider, model=model):
                if self.provider == "anthropic":
                    text, calls, assistant_msg, usage = self._call_anthropic_tools(
                        model, system, messages, tools, tool_choice, max_tokens)
                else:
                    text, calls, assistant_msg, usage = self._call_openai_tools(
                        model, system, messages, tools, tool_choice, max_tokens)
        except Exception as e:
            self._rec_llm(self.provider, False, (_t.perf_counter() - _t0) * 1000.0)
            _fill_status(status, DEGRADED, provider=self.provider,
                         error=f"{type(e).__name__}: {e}")
            return {"supported": True, "text": "", "tool_calls": [],
                    "assistant_msg": None, "error": str(e)}
        _fill_status(status, REAL, provider=self.provider)
        self._rec_llm(self.provider, True, (_t.perf_counter() - _t0) * 1000.0)
        if getattr(self, "meter", None) is not None:
            try:
                # 计量优先用 API 返回的真实 usage（
                # usage=None → 工具轮调用全部落 estimated 记录,虚增估算占比;
                # estimated 标记必须反映真实来源,不得把有 usage 的调用记成估算)。
                self.meter.measure_call(system=system, messages=messages,
                                        output=text, provider=self.provider,
                                        model=model, agent_id=agent_id, usage=usage)
            except Exception:
                pass
        return {"supported": True, "text": text,
                "tool_calls": calls, "assistant_msg": assistant_msg}

    def _call_openai_tools(self, model, system, messages, tools, tool_choice, max_tokens):
        """openai 家族:chat.completions.create + tools,解析 tool_calls 为归一化结构。
        返回 (text, calls, assistant_msg)。"""
        msgs = [{"role": "system", "content": system}] + list(messages)
        resp = self._client.chat.completions.create(
            model=model, max_tokens=max_tokens, messages=msgs,
            tools=tools, tool_choice=tool_choice)
        m = resp.choices[0].message
        calls = []
        raw_tcs = []
        for tc in (getattr(m, "tool_calls", None) or []):
            import json as _json
            raw_args = tc.function.arguments or "{}"
            parse_failed = False
            try:
                args = _json.loads(raw_args)
                if not isinstance(args, dict):
                    args, parse_failed = {}, True
            except Exception:
                args, parse_failed = {}, True
            if parse_failed:
                try:
                    from .tracing import span as _span
                    with _span("llm.tool_args_unparsable",
                               tool=tc.function.name, raw=str(raw_args)[:200]):
                        pass
                except Exception:
                    pass
            calls.append({"id": tc.id, "name": tc.function.name, "args": args,
                          "args_parse_failed": parse_failed})
            raw_tcs.append({"id": tc.id, "type": "function",
                            "function": {"name": tc.function.name,
                                         "arguments": tc.function.arguments}})
        assistant_msg = {"role": "assistant", "content": m.content or ""}
        if raw_tcs:
            assistant_msg["tool_calls"] = raw_tcs
        u = getattr(resp, "usage", None)
        usage = ({"input_tokens": getattr(u, "prompt_tokens", None),
                  "output_tokens": getattr(u, "completion_tokens", None)} if u else None)
        return (m.content or ""), calls, assistant_msg, usage

    def _call_anthropic_tools(self, model, system, messages, tools, tool_choice, max_tokens):
        """anthropic 原生 tool_use:openai tools 格式 → anthropic 格式,调 messages.create,
        解析 content block(tool_use 的 input 是原生结构化 dict,无需 JSON 解析)。
        返回 (text, calls, assistant_msg)。
        tool_choice=none → 映射 {type:none},但**仍传 tools**:anthropic 要求历史含 tool_use
        block 时请求必须带 tools 定义,否则报错(收敛轮的历史里必有 tool_use)。"""
        kwargs = {}
        anthropic_tools = self._to_anthropic_tools(tools)
        if anthropic_tools:
            kwargs["tools"] = anthropic_tools
        kwargs["tool_choice"] = self._to_anthropic_tool_choice(tool_choice)
        resp = self._client.messages.create(
            model=model, max_tokens=max_tokens, system=system,
            messages=messages, **kwargs)
        text_parts = []
        calls = []
        blocks = []
        for b in (resp.content or []):
            t = getattr(b, "type", "")
            if t == "text":
                txt = getattr(b, "text", "") or ""
                text_parts.append(txt)
                blocks.append({"type": "text", "text": txt})
            elif t == "tool_use":
                args = getattr(b, "input", None) or {}
                calls.append({"id": getattr(b, "id", ""), "name": getattr(b, "name", ""),
                              "args": args, "args_parse_failed": False})
                blocks.append({"type": "tool_use", "id": getattr(b, "id", ""),
                               "name": getattr(b, "name", ""), "input": args})
        text = "".join(text_parts)
        assistant_msg = {"role": "assistant", "content": blocks}
        u = getattr(resp, "usage", None)
        usage = ({"input_tokens": getattr(u, "input_tokens", None),
                  "output_tokens": getattr(u, "output_tokens", None)} if u else None)
        return text, calls, assistant_msg, usage

    def format_tool_result(self, tool_call: dict, result: str) -> dict:
        """把一次工具执行结果封装成 provider 原生消息,供追加进 messages 再喂回模型。
        openai 家族:{role: tool, tool_call_id, content};
        anthropic:{role: user, content:[{type: tool_result, tool_use_id, content}]}。"""
        if self.provider == "anthropic":
            return {"role": "user", "content": [
                {"type": "tool_result",
                 "tool_use_id": tool_call.get("id", ""),
                 "content": str(result)}]}
        return {"role": "tool", "tool_call_id": tool_call.get("id", ""),
                "content": str(result)}

    def _stub(self, messages: list) -> str:
        """无模型可用时的降级回复(never_configured 场景的合理兜底)。

        诚实性契约(与 base.py §二「真相优先」对齐):
          · 措辞**不得**包含「已完成」「已处理」「已给出方案」等完成态动词
            —— 旧文案「已完成处理:检索相关记忆、分析要点…」把「什么都没做」
            包装成了「做完」,是假成功;
          · 必须显式告知未执行,并给出恢复动作;
          · 仍保留原 task_line 提取(贴合任务,便于 Harness 观察与用户识别)。
        注:故障降级(call_failed)路径**不再走本函数**,见 complete() 中 _mark_degraded 分支。
        """
        user_text = str(messages[-1]["content"]) if messages else ""
        task_line = user_text
        for marker in ["任务：", "财务任务：", "行程任务：", "学习任务：",
                       "请协助处理以下任务：", "请处理"]:
            if marker in user_text:
                task_line = user_text.split(marker, 1)[1]
                break
        task_line = task_line.strip().split("\n")[0][:80]
        return (f"【未执行】当前没有可用的模型服务,本次未进行推理,也没有执行任何工具。\n"
                f"待处理任务:「{task_line}」\n"
                f"恢复方式:配置任一模型 Key(见 .env.example)后重试。\n"
                f"(STUB · 此为降级占位,非真实结果)")

    def _mark_degraded(self, reason: str) -> None:
        """标记本次调用为「故障降级」(区别于 is_stub 的「从未配置」)。

        调用级状态归属由 `CallStatus` 承担(core/call_status.py):同实例并发多个
        任务时,per-call 布尔会被串扰,故不再提供 `take_call_degraded()`。
        这里只保留 Router 级的降级文案与告警,供监控/bench 观测。
        观测手段(tracing)包在 try 里 —— 可观测性是增强项,不能因它失败影响主流程。
        """
        self.degraded = True
        self.degraded_reason = ((self.degraded_reason + " | ")
                                if self.degraded_reason else "") + str(reason)
        try:
            from .tracing import span as _span
            with _span("llm.degraded", provider=self.provider, reason=str(reason)[:200]):
                pass
        except Exception:
            pass

    def is_degraded(self) -> bool:
        """本次(或最近一次)调用是否因**故障**降级。区别于 is_stub(从未配置)。"""
        return bool(self.degraded)

    def switch(self, provider: str, model: str | None = None):
        """运行时切换 provider(多模型路由的核心能力)。
        显式给 model → 锁定该模型(不分档,尊重用户选择);只切 provider(model 空)→ 清锁用分档。"""
        self.provider = provider
        self._locked_model = (model or "").strip()
        self.model = self._locked_model or DEFAULT_MODELS.get(provider, self.model)
        self._init_client()
        return self.info()

    def info(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "active": not self.is_stub,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason[:200],
            "fallback_reason": self.fallback_reason,
            "client_ready": self._client is not None,
            "available_providers": self.available_providers(),
        }

    @staticmethod
    def available_providers() -> list:
        """列出当前环境已配置 key 的 provider。"""
        out = []
        for p, env in PROVIDER_ENV.items():
            out.append({"provider": p, "configured": bool(os.environ.get(env)),
                        "default_model": DEFAULT_MODELS.get(p, "")})
        return out
