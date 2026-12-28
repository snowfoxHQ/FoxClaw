"""Broker 运行时:治理宿主侧单例(foxclaw 主进程,基准)。

启用开关:`FOXCLAW_CREDENTIAL_BROKER=1`(默认关 —— 新增面零行为变化,与
守门人开关同款渐进式接线)。关闭时 `get_broker_client()` 抛
BrokerUnavailable,生产路径全部退回现状。

任务生命周期 /):`install_task_hook()` 把
TaskContext 终态(COMPLETED/PARTIAL/FAILED/INTERRUPTED/BLOCKED)接到
`notify_task_ended` → Broker `revoke_task`,任务结算即撤销其全部 Grant。
"""
from __future__ import annotations

import os
import sys

from .broker_client import BrokerUnavailable


def broker_enabled() -> bool:
    return os.environ.get("FOXCLAW_CREDENTIAL_BROKER", "") == "1"


_client = None
_hook_installed = False


def _alive(client) -> bool:
    """探活:进程在 + IPC 往返正常(顺带惰性启动代理,注册制入口)。"""
    proc = getattr(client, "_proc", None)
    if proc is None or proc.poll() is not None:
        return False
    try:
        client.chat_proxy_info()
        return True
    except Exception:
        return False


def _resync_upstreams(client) -> None:
    """Broker 重生后回放 upstream 登记(登记只存于 Broker 进程内存;
    ref→key 在 Vault(keyring)持久,重启天然保留,无需回放)。

    本函数运行在治理宿主侧(与 llm_admin 同信任级),不是 Agent 可达面。
    """
    import json

    try:
        data_dir = os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")
        path = os.path.join(data_dir, "custom_models.json")
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as f:
            models = json.load(f)
        n = 0
        for m in (models if isinstance(models, list) else []):
            name = str(m.get("name") or "")
            base = str(m.get("base_url") or "").strip()
            if name and base:
                client.register_chat_upstream(f"llm:{name}", base)
                n += 1
        if n:
            print(f"[CredBroker] 重生后重放 upstream 登记 ×{n}",
                  file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[CredBroker] ⚠ upstream 登记重放失败(聊天代理需在管理面"
              f"重新保存后生效): {e}", file=sys.stderr, flush=True)


def get_broker_client():
    """返回(惰性启动/探活重生的)Broker 进程客户端。未启用 → BrokerUnavailable。"""
    global _client, _hook_installed
    if not broker_enabled():
        raise BrokerUnavailable("FOXCLAW_CREDENTIAL_BROKER 未启用")
    if _client is not None and not _alive(_client):
        print("[CredBroker] ⚠ Broker 进程已死亡,探活重生",
              file=sys.stderr, flush=True)
        try:
            _client.close()
        except Exception:
            pass
        _client = None
    if _client is None:
        from .broker_client import CredentialBrokerClient

        data_dir = os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")
        _client = CredentialBrokerClient(data_dir=data_dir)
        _install_task_hook()
        _resync_upstreams(_client)
    return _client


def notify_task_ended(task_id: str) -> None:
    """任务终态 → 撤销该任务全部有效 Grant。失败只告警,不影响任务结算。"""
    if _client is None or not broker_enabled():
        return
    try:
        _client.revoke_task(task_id)
    except Exception as e:
        print(f"[CredBroker] ⚠ 任务终态撤销失败(task={task_id}): {e}",
              file=sys.stderr, flush=True)


def chat_proxy_for(name: str) -> dict:
    """custom 模型的受控聊天端点(模式 A)。

 返回 {"base_url": 回环代理 URL, "api_key": 会话令牌} —— 主进程 SDK 用它
 替代 (真key, 真base_url),key 不再进入主进程。未启用/不可达 → 异常,由
 调用方 fail-closed:不回退到进程内明文 key)。
 """
    client = get_broker_client()
    info = client.chat_proxy_info()
    port = int(info.get("port") or 0)
    if not port:
        from .broker_client import BrokerUnavailable

        raise BrokerUnavailable("聊天凭证代理未启动")
    from urllib.parse import quote

    return {"base_url": f"http://127.0.0.1:{port}/llm/{quote(str(name), safe='')}",
            "api_key": client.session_token}


# ── preset providers 凭证收编(/T01 收尾) ──────────────────────────

# 可走回环代理的 preset 家族及其上游认证形态。OpenAI 兼容家族用 Bearer;
# anthropic SDK 用 x-api-key 头;google 经官方 OpenAI 兼容端点
# (/v1beta/openai)收编,同样用 Bearer,真 key 只在 Broker 进程注入。
# local 无真实凭证,无需收编。
_PRESET_AUTH_STYLE = {
    "openai":   "bearer",
    "deepseek": "bearer",
    "qwen":     "bearer",
    "minimax":  "bearer",
    "generic":  "bearer",
    "anthropic": "x-api-key",
    "google":   "bearer",
}
_mirrored_presets: set[str] = set()


def preset_mirrored(provider: str) -> bool:
    """该 preset provider 的 key 是否已收编进 Broker(供路由探测在 env 擦除后仍可见)。"""
    return provider in _mirrored_presets


def _preset_env(provider: str) -> tuple[str, str]:
    """读取 preset provider 的 (env key, upstream base)。"""
    if provider == "openai":
        return os.environ.get("OPENAI_API_KEY", ""), "https://api.openai.com/v1"
    if provider == "deepseek":
        return os.environ.get("DEEPSEEK_API_KEY", ""), "https://api.deepseek.com/v1"
    if provider == "anthropic":
        # anthropic SDK 的 base_url 默认 https://api.anthropic.com,路径 /v1/messages
        # 由 SDK 拼接 —— 代理转发段 = upstream base + SDK 相对路径,刚好对齐
        return (os.environ.get("ANTHROPIC_API_KEY", ""),
                os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"))
    if provider == "qwen":
        return (os.environ.get("DASHSCOPE_API_KEY", ""),
                "https://dashscope.aliyuncs.com/compatible-mode/v1")
    if provider == "google":
        return (os.environ.get("GOOGLE_API_KEY", ""),
                "https://generativelanguage.googleapis.com/v1beta/openai")
    if provider == "minimax":
        return (os.environ.get("MINIMAX_API_KEY", ""),
                os.environ.get("MINIMAX_BASE_URL", "https://api.minimaxi.com/v1"))
    key = os.environ.get("LLM_API_KEY") or os.environ.get("GENERIC_LLM_API_KEY") or ""
    base = os.environ.get("LLM_BASE_URL") or os.environ.get("GENERIC_LLM_BASE_URL") or ""
    return key, base


def ensure_preset_upstream(provider: str) -> dict:
    """preset provider 凭证收编:env key → Broker Vault + 回环代理登记。

    幂等(同 ref 覆盖入库);成功返回 chat_proxy 形状端点,调用方应随后擦除
    os.environ 中的明文 key。Broker 不可达 → 抛异常,由调用方 fail-closed
    (:不回退到进程内明文 key)。
    """
    style = _PRESET_AUTH_STYLE.get(provider)
    if style is None:
        raise BrokerUnavailable(f"{provider} 不支持凭证收编(非收编家族)")
    if provider in _mirrored_presets:
        return chat_proxy_for(f"preset:{provider}")
    key, base = _preset_env(provider)
    if not key or not base:
        raise BrokerUnavailable(f"{provider} 未配置 API Key 或 BASE_URL,无法收编")
    client = get_broker_client()
    ref = f"llm:preset:{provider}"
    client.vault_store(ref, "llm_api_key", key)
    client.register_chat_upstream(ref, base, auth_style=style)
    _mirrored_presets.add(provider)
    # chat_proxy_for 参数是 URL 段(代理侧自加 "llm:" 前缀),不是完整 ref
    return chat_proxy_for(f"preset:{provider}")


def _install_task_hook() -> None:
    """把 TaskContext 终态接到撤销钩子(idempotent)。"""
    global _hook_installed
    if _hook_installed:
        return
    from ..core import task_context

    task_context.on_task_terminal(lambda task_id, status: notify_task_ended(task_id))
    _hook_installed = True
