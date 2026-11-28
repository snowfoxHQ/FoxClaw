"""Broker 运行时:治理宿主侧单例(foxclaw 主进程,基准 G2)。

启用开关:`FOXCLAW_CREDENTIAL_BROKER=1`(默认关 —— 新增面零行为变化,与
守门人开关同款渐进式接线)。关闭时 `get_broker_client()` 抛
BrokerUnavailable,生产路径全部退回现状。

任务生命周期(G2-2 / 基准 §5.2 规则 10):`install_task_hook()` 把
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


def get_broker_client():
    """返回(惰性启动的)Broker 进程客户端。未启用 → BrokerUnavailable。"""
    global _client, _hook_installed
    if not broker_enabled():
        raise BrokerUnavailable("FOXCLAW_CREDENTIAL_BROKER 未启用")
    if _client is None:
        from .broker_client import CredentialBrokerClient

        data_dir = os.environ.get("FOXCLAW_DATA_DIR", "./foxclaw_data")
        _client = CredentialBrokerClient(data_dir=data_dir)
        _install_task_hook()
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
    """custom 模型的受控聊天端点(G2-3,基准 §6.1 模式 A)。

    返回 {"base_url": 回环代理 URL, "api_key": 会话令牌} —— 主进程 SDK 用它
    替代 (真key, 真base_url),key 不再进入主进程。未启用/不可达 → 异常,由
    调用方 fail-closed(§5.2:不回退到进程内明文 key)。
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


def _install_task_hook() -> None:
    """把 TaskContext 终态接到撤销钩子(idempotent)。"""
    global _hook_installed
    if _hook_installed:
        return
    from ..core import task_context

    task_context.on_task_terminal(lambda task_id, status: notify_task_ended(task_id))
    _hook_installed = True
