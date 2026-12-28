"""可插拔 CUA 后端层：统一动作空间 + 后端注册表 + 风险分级路由 + 失败分类。

只产出候选动作与元数据，不执行动作、不绕过 desktop_act。
闭源后端默认不注册；是否把截图发往第三方由用户 opt-in（见各自后端 meta.local）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from ..core import failure_policy as _fp

# 统一动作空间：后端产出必须先归一化到这里，再逐条过 desktop_act。
VISUAL_ACTIONS = frozenset({
    "mouse:move", "mouse:click", "mouse:right_click", "mouse:double_click",
    "mouse:drag", "mouse:scroll",
    "keyboard:type", "keyboard:press", "keyboard:hotkey",
    "window:focus", "window:close", "window:minimize", "window:maximize", "window:restore",
    "ui:invoke", "ui:set_value", "ui:select", "ui:toggle", "ui:expand", "ui:collapse", "ui:click",
})
CLI_ACTIONS = frozenset({"shell:run", "file:read", "file:write"})

TIER_LOCAL = "local"
TIER_STANDARD = "standard"
TIER_STRONGEST = "strongest"


@dataclass(frozen=True)
class CuaAction:
    """归一化后的单条候选动作。channel='gui'|'cli' 决定分流去处。"""
    type: str
    args: dict = field(default_factory=dict)

    @property
    def channel(self) -> str:
        return "cli" if self.type in CLI_ACTIONS else "gui"


@dataclass(frozen=True)
class BackendMeta:
    """数据驻留声明 + 版本留痕：闭源后端必须如实填写 endpoint/region。"""
    name: str
    endpoint: str
    region: str
    local: bool
    tier: str = TIER_STANDARD
    version: str = ""


class CuaBackend(Protocol):
    meta: BackendMeta

    def decide(self, screenshot_b64: str, task_goal: str,
               history: list | None = None) -> list[CuaAction]: ...


# 风险分级：命中高危即最强后端 + 强制 HITL；低危优先本地省成本（若可用）。
# 与 CuaDecider 共用同一份高危词表，避免两条 CUA 链路风险判定分叉。
HIGH_RISK_RE = re.compile(
    r"付款|支付|转账|删除|清空|覆盖|替换|提交订单|下单|汇款|充值|购买|确认支付|"
    r"删除文件|发送|提交|格式化|密码|凭据|凭证|安装|卸载|退出|"
    r"password|credential|pay|delete|remove|send|submit|purchase|format",
    re.I)
_HIGH_RISK = HIGH_RISK_RE
_LOW_RISK = re.compile(r"滚动|翻页|查找|查询|读取|查看|浏览|下拉|上滑|搜索|定位")


@dataclass(frozen=True)
class Route:
    backend_name: str
    force_hitl: bool
    reason: str


def route_backend(task_goal: str, available: list[str], *, default: str = "",
                  local_name: str = "local", strongest_name: str = "") -> Route:
    """按任务目标文本确定性分级路由。available 未含目标后端时 fail-closed 退回 default。

    不调用模型、不依赖外部状态；规则确定、可测。风险只看文本关键词，
    真正的 destructive/external 仍由 desktop_act 的 PolicyGate 独立裁决。
    """
    goal = str(task_goal or "")
    if _HIGH_RISK.search(goal):
        cand = strongest_name or default
        if cand in available:
            return Route(cand, True, "高危意图→最强后端+强制HITL")
        # 无最强后端可用：不静默降级执行高危动作，交人工。
        return Route("", True, "高危意图但无最强后端可用→拒绝路由")
    if _LOW_RISK.search(goal):
        if local_name in available:
            return Route(local_name, False, "低危意图→本地后端省成本")
    if default in available:
        return Route(default, False, "默认后端")
    if local_name in available:
        return Route(local_name, False, "兜底本地后端")
    return Route("", False, "无可用后端→fail-closed")


# schema 归一化：各家动作名 → 统一动作。未知动作丢弃，不猜测。
_SCHEMA_ALIASES = {
    # Claude computer_use / OpenAI computer use 常见命名
    "click": "mouse:click", "left_click": "mouse:click", "right_click": "mouse:right_click",
    "double_click": "mouse:double_click", "move": "mouse:move", "mouse_move": "mouse:move",
    "drag": "mouse:drag", "scroll": "mouse:scroll",
    "type": "keyboard:type", "key": "keyboard:press", "press": "keyboard:press",
    "hotkey": "keyboard:hotkey", "key_press": "keyboard:press",
    "wait": "reveal:wait", "hover": "reveal:hover",
    # 已归一的名字直接透传
}


def normalize_actions(raw: list | None) -> list[CuaAction]:
    """把后端原始 actions 归一到统一动作空间；过滤未知/畸形项。"""
    out: list[CuaAction] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("action") or item.get("type") or "").strip().lower()
        canonical = _SCHEMA_ALIASES.get(name, name)
        if canonical not in VISUAL_ACTIONS and canonical not in CLI_ACTIONS:
            continue
        args = item.get("args")
        if args is None:
            args = {k: v for k, v in item.items() if k not in ("action", "type")}
        if not isinstance(args, dict):
            continue
        out.append(CuaAction(canonical, args))
    return out


# 失败分类：复用 failure_policy 的文本特征，补充闭源 API 专有失败。
_CONTENT_FILTERED = "content_filtered"
_VERSION_DRIFT = "version_drift"

_CUA_EXTRA_RULES = (
    (_CONTENT_FILTERED, ("content filter", "content_policy", "内容审核", "违反政策", "safety")),
    (_VERSION_DRIFT, ("版本漂移", "model not found", "unknown model", "模型不存在")),
)


@dataclass(frozen=True)
class FailureDecision:
    kind: str
    action: str
    hint: str


def classify_cua_error(text: str) -> FailureDecision:
    """429/超时→retry(或降级本地)；内容审核→hand_to_human 不重试；版本漂移→留痕。"""
    t = str(text or "")
    low = t.lower()
    for kind, needles in _CUA_EXTRA_RULES:
        if any(n in low or n in t for n in needles):
            if kind == _CONTENT_FILTERED:
                return FailureDecision(kind, _fp.HAND_TO_HUMAN,
                                       "内容审核拒绝：不重试，转人工处理")
            return FailureDecision(kind, _fp.NONE,
                                   "模型版本漂移：记录 backend_version 后交人工复核")
    # CUA 异常文本本身就是失败，不需要工具回注文本的 looks_like_failure 门槛。
    # 直接复用 failure_policy 的特征表与动作表；propose 只读，timeout/transient 可重试。
    low = t.lower()
    kind = _fp.UNKNOWN
    for k, needles in _fp._RULES:
        if any(n in low for n in needles):
            kind = k
            break
    action, _retryable, hint = _fp._ACTIONS.get(kind, _fp._ACTIONS[_fp.UNKNOWN])
    if action == _fp.RETRY:
        hint = "超时/限流：可重试一次或降级本地后端，不手工放行未授权动作。"
    return FailureDecision(kind, action, hint)


class BackendRegistry:
    """按名注册/解析后端；未注册 fail-closed。"""

    def __init__(self):
        self._items: dict[str, CuaBackend] = {}

    def register(self, backend: CuaBackend) -> None:
        self._items[backend.meta.name] = backend

    def get(self, name: str) -> CuaBackend | None:
        return self._items.get(str(name or ""))

    def names(self) -> list[str]:
        return sorted(self._items)
