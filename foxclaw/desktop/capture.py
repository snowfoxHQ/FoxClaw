"""屏幕截图后端：mss 跨平台采集 + Pillow 编码 PNG。"""
import base64
from io import BytesIO

from .windows import window_rect_sync


def _clamp_region(region, bounds) -> dict | None:
    """把请求区域裁剪到虚拟屏幕范围；完全在屏外返回 None。"""
    x1 = max(int(bounds["left"]), int(region["x"]))
    y1 = max(int(bounds["top"]), int(region["y"]))
    x2 = min(int(bounds["left"]) + int(bounds["width"]),
             int(region["x"]) + int(region["width"]))
    y2 = min(int(bounds["top"]) + int(bounds["height"]),
             int(region["y"]) + int(region["height"]))
    if x2 <= x1 or y2 <= y1:
        return None
    return {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}


def capture_screen(region=None, target="") -> dict:
    """全屏 / 区域 / 窗口截图，返回 base64 PNG。由 DesktopService 派发到工作线程。"""
    from mss import mss
    from PIL import Image

    with mss() as sct:
        virtual = sct.monitors[0]
        window = None
        if target not in (None, ""):
            window = window_rect_sync(str(target))
            if not window.get("ok"):
                out = {"ok": False, "error": window.get("error", "无法定位窗口")}
                if "available" in window:
                    out["available"] = window["available"]
                return out
            region = window["rect"]
        if region is not None:
            if not isinstance(region, dict):
                return {"ok": False, "error": "region 必须是对象"}
            try:
                if int(region["width"]) <= 0 or int(region["height"]) <= 0:
                    return {"ok": False, "error": "region 宽高必须为正整数"}
                grab_region = _clamp_region(region, virtual)
            except (KeyError, TypeError, ValueError):
                return {"ok": False, "error": "region 参数无效"}
            if grab_region is None:
                return {"ok": False, "error": "截取区域超出屏幕范围"}
        else:
            grab_region = sct.monitors[1] if len(sct.monitors) > 1 else virtual
        shot = sct.grab(grab_region)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        buf = BytesIO()
        img.save(buf, format="PNG")
        result = {
            "ok": True,
            "image": {
                "width": img.width,
                "height": img.height,
                "format": "png",
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            },
            "region": {
                "x": grab_region["left"],
                "y": grab_region["top"],
                "width": grab_region["width"],
                "height": grab_region["height"],
            },
        }
        if window is not None:
            result["window"] = {"target": str(target), "handle": window["handle"]}
        return result
