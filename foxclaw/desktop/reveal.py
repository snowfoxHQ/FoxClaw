"""RevealActuator：目标需要交互才显现时的揭示动作序列。

只产出候选动作序列（desktop 可执行动作类型），供调用方逐条过 desktop_act 执行；
本身不执行，授权仍由 desktop_act 把关。delay_seconds 是无桌面副作用的纯等待。
"""
from __future__ import annotations

from dataclasses import dataclass

from .cua_backends import CuaAction


@dataclass(frozen=True)
class RevealPlan:
    actions: list[CuaAction]
    strategy: str
    reason: str
    delay_seconds: float = 0.0


def plan_reveal(strategy: str = "scroll", *, locator: str = "",
                x: int = 0, y: int = 0, direction: str = "down",
                steps: int = 3) -> RevealPlan:
    """按策略生成揭示序列。strategy ∈ scroll/hover/expand/wait。

    产出均为 desktop_action_spec 已知动作；wait 用 delay_seconds 承载等待。
    """
    steps = max(1, min(int(steps or 1), 20))
    s = str(strategy or "scroll").lower()

    if s == "scroll":
        dy = -360 if direction == "up" else 360
        acts = [CuaAction("mouse:scroll", {"x": x, "y": y, "dx": 0, "dy": dy})
                for _ in range(steps)]
        return RevealPlan(acts, s, "滚动揭示视口外目标")
    if s == "hover":
        return RevealPlan([CuaAction("mouse:move", {"x": x, "y": y})], s,
                          "移动指针到目标坐标以悬停展开菜单")
    if s == "expand":
        return RevealPlan([CuaAction("ui:expand", {"locator": locator})], s,
                          "展开 UIA 元素揭示子目标")
    if s == "wait":
        return RevealPlan([], s, "等待渲染/动画完成", delay_seconds=min(float(steps), 10.0))
    return RevealPlan([], s, f"未知揭示策略: {s}")
