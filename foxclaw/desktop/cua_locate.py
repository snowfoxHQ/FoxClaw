"""元素重查与坐标合理性校验原语（执行前确定性检查，失败即拒绝、不重试）。

- A11y 元素编号/定位器：必须先有观测快照，执行前重查索引/名称/类型/automation_id，
  变化、越界或命中敏感字段即拒绝；
- 像素坐标：只接受来自 find/locate 结果或足够接近其结果的位置，无基线拒绝；
- 文本控件：set_value 前校验目标元素类型是文本框。
"""
from __future__ import annotations

import math
import re

_SENSITIVE = re.compile(
    r"password|passcode|passwd|密码|口令|验证码|secret|token|pin\b", re.I)
_TEXT_INPUT_TYPES = frozenset({"edit", "document"})
_COORD_ACTIONS = frozenset({"mouse:click", "mouse:double_click", "mouse:move",
                            "mouse:right_click", "mouse:drag"})


def _rect_bbox(rect):
    try:
        x, y, w, h = (float(rect[i]) for i in range(4))
        if w > 0 and h > 0:
            return {"x": x, "y": y, "width": w, "height": h}
    except Exception:
        pass
    return None


def _center_of(item: dict):
    center = item.get("center")
    if isinstance(center, (list, tuple)) and len(center) >= 2:
        try:
            return (float(center[0]), float(center[1]))
        except (TypeError, ValueError):
            return None
    bbox = _rect_bbox(item.get("rect")) or _rect_bbox(item)
    if bbox:
        return (bbox["x"] + bbox["width"] / 2.0, bbox["y"] + bbox["height"] / 2.0)
    return None


class ElementValidator:
    def __init__(self, tree_fn=None, *, tolerance: float = 12.0,
                 allowed_region: dict | None = None):
        self._tree_fn = tree_fn
        self.tolerance = max(0.0, float(tolerance))
        self.allowed_region = dict(allowed_region) if isinstance(allowed_region, dict) else None
        self._trees: dict[str, list[dict]] = {}
        self._observed: dict[tuple[str, int], dict] = {}
        self._find_points: list[dict] = []

    @staticmethod
    def _is_sensitive(value: str) -> bool:
        return bool(_SENSITIVE.search(str(value or "")))

    def _in_region(self, point: tuple | None, bbox: dict | None = None) -> bool:
        if self.allowed_region is None:
            return True
        reg = _rect_bbox(self.allowed_region) or self.allowed_region
        try:
            rx, ry = float(reg["x"]), float(reg["y"])
            rw, rh = float(reg["width"]), float(reg["height"])
        except Exception:
            return False
        if bbox:
            if bbox["x"] < rx or bbox["y"] < ry or \
                    bbox["x"] + bbox["width"] > rx + rw or \
                    bbox["y"] + bbox["height"] > ry + rh:
                return False
            return True
        if point is None:
            return False
        return rx <= point[0] <= rx + rw and ry <= point[1] <= ry + rh

    def record_tree(self, result_or_elements, target: str = "") -> list[dict]:
        """记录一次已观测元素树（作为后续身份比对基线）。"""
        elements = result_or_elements
        if isinstance(result_or_elements, dict):
            elements = result_or_elements.get("elements") or []
        out = []
        for e in elements or []:
            if not isinstance(e, dict):
                continue
            try:
                idx = int(e.get("index"))
            except (TypeError, ValueError):
                continue
            item = {
                "index": idx,
                "name": str(e.get("name", "") or ""),
                "type": str(e.get("type", "") or ""),
                "automation_id": str(e.get("automation_id", "") or ""),
                "rect": _rect_bbox(e.get("rect")),
                "center": _center_of(e),
            }
            out.append(item)
            self._observed[(str(target or ""), idx)] = item
        self._trees[str(target or "")] = out
        return out

    def _current_tree(self, target: str = "") -> list[dict] | None:
        if self._tree_fn is None:
            return None
        try:
            result = self._tree_fn(target)
        except Exception:
            return None
        if not isinstance(result, dict) or not result.get("ok"):
            return None
        out = []
        for e in result.get("elements") or []:
            if not isinstance(e, dict):
                continue
            try:
                idx = int(e.get("index"))
            except (TypeError, ValueError):
                continue
            out.append({
                "index": idx, "name": str(e.get("name", "") or ""),
                "type": str(e.get("type", "") or ""),
                "automation_id": str(e.get("automation_id", "") or ""),
                "rect": _rect_bbox(e.get("rect")),
                "center": _center_of(e),
            })
        return out

    def observe_result(self, action: str, args: dict, result: dict, target: str = "") -> None:
        """执行后记账：find/ui:locate 结果可作为后续坐标合法性基线。"""
        if action != "ui:locate" or not isinstance(result, dict) or not result.get("ok"):
            return
        center = _center_of(result)
        if center is None:
            return
        locator = (args or {}).get("locator") if isinstance(args, dict) else None
        loc = dict(locator) if isinstance(locator, dict) else {}
        self._find_points.append({"point": center, "locator": loc,
                                  "target": str(target or ""),
                                  "name": str(result.get("name", "") or ""),
                                  "type": str(result.get("type", "") or "")})
        if len(self._find_points) > 64:
            self._find_points = self._find_points[-64:]
        if loc.get("index") is not None:
            try:
                idx = int(loc["index"])
            except (TypeError, ValueError):
                idx = None
            if idx is not None:
                item = {
                    "index": idx, "name": str(result.get("name", "") or ""),
                    "type": str(result.get("type", "") or ""),
                    "automation_id": "",
                    "rect": _rect_bbox(result.get("rect")),
                    "center": center,
                }
                self._observed[(str(target or ""), idx)] = item

    def _fail(self, reason: str) -> dict:
        return {"ok": False, "denied": True, "reason": reason, "validation": "element"}

    def _validate_locator(self, action: str, locator: dict, args: dict,
                          target: str = "") -> dict:
        if not isinstance(locator, dict) or not locator:
            return self._fail("缺少元素定位器")
        for key in ("name", "automation_id"):
            val = str(locator.get(key) or "")
            if val and self._is_sensitive(val):
                return self._fail("拒绝操作敏感/密码字段")
        current = self._current_tree(target)
        if current is None:
            return self._fail("无法重查元素树，拒绝执行")
        by_index = None
        if locator.get("index") is not None:
            try:
                idx = int(locator["index"])
            except (TypeError, ValueError):
                return self._fail("元素编号无效")
            baseline = self._observed.get((str(target or ""), idx))
            if baseline is None:
                return self._fail("元素未先观测，无法校验身份")
            for e in current:
                if e["index"] == idx:
                    by_index = e
                    break
            if by_index is None:
                return self._fail("元素已不存在(编号变化)")
            for key in ("name", "type", "automation_id"):
                if baseline.get(key) and by_index.get(key) != baseline.get(key):
                    return self._fail(f"元素身份已变化: {key}")
        else:
            match_key = "automation_id" if locator.get("automation_id") else "name"
            if not locator.get(match_key):
                return self._fail("定位器缺少可重查字段")
            for e in current:
                if e.get(match_key) == str(locator.get(match_key)):
                    by_index = e
                    break
            if by_index is None:
                return self._fail("目标元素已不存在")
        if self._is_sensitive(by_index.get("name")) or self._is_sensitive(by_index.get("automation_id")):
            return self._fail("拒绝操作敏感/密码字段")
        if not self._in_region(by_index.get("center"), by_index.get("rect")):
            return self._fail("元素不在允许区域内")
        if action == "ui:set_value":
            etype = str(by_index.get("type", "")).lower()
            if etype not in _TEXT_INPUT_TYPES:
                return self._fail("set_value 目标不是可校验文本控件")
        return {"ok": True, "resolved_center": by_index.get("center")}

    def _validate_coords(self, action: str, args: dict) -> dict:
        if not self._find_points:
            return self._fail("坐标未来自 find/locate 结果，拒绝执行")
        points = []
        try:
            points.append((float(args.get("x")), float(args.get("y"))))
            if action == "mouse:drag":
                points.append((float(args.get("x2")), float(args.get("y2"))))
        except (TypeError, ValueError):
            return self._fail("坐标参数无效")
        for p in points:
            if not self._in_region(p):
                return self._fail("坐标不在允许区域内")
            nearest = min(
                math.hypot(p[0] - fp["point"][0], p[1] - fp["point"][1])
                for fp in self._find_points)
            if nearest > self.tolerance:
                return self._fail("坐标与 find 结果距离过远")
        return {"ok": True}

    def validate(self, action: str, args: dict, target: str = "") -> dict:
        args = args or {}
        if action in ("ui:click", "ui:invoke", "ui:set_value", "ui:select",
                      "ui:toggle", "ui:expand", "ui:collapse"):
            locator = args.get("locator")
            if locator is None:
                return self._fail("缺少元素定位器")
            target = str(args.get("target") or target or "")
            return self._validate_locator(action, locator, args, target)
        if action == "ui:locate":
            locator = args.get("locator")
            if isinstance(locator, dict):
                for key in ("name", "automation_id"):
                    val = str(locator.get(key) or "")
                    if val and self._is_sensitive(val):
                        return self._fail("拒绝定位敏感/密码字段")
            return {"ok": True}
        if action in _COORD_ACTIONS:
            return self._validate_coords(action, args)
        return {"ok": True}
