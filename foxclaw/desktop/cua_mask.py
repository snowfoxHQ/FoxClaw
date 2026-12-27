"""截图出设备前的敏感区域遮罩：闭源 CUA 后端发送前调用。

无 Pillow 时 fail-closed：返回 masked=False + reason，调用方（闭源后端）应据标记拒绝发送，
而不是把未遮罩截图静默外发。区域由调用方按像素给出（通常由 UIA 定位密码/支付框）。
"""
from __future__ import annotations

import base64
import hashlib
import io


def _sha256_b64(data_b64: str) -> str:
    try:
        return hashlib.sha256(base64.b64decode(data_b64)).hexdigest()
    except Exception:
        return hashlib.sha256(str(data_b64).encode("utf-8", "replace")).hexdigest()


def mask_sensitive_regions(image_b64: str, regions: list | None = None,
                           fill=(0, 0, 0)) -> dict:
    """对 base64 PNG 的给定矩形区域做实心遮罩。

    regions: [{"x","y","width","height"}]，像素坐标；空列表=不遮罩但标记 masked=True。
    返回 {"image":<b64>, "masked":bool, "regions":int, "sha256_before":..., "sha256_after":..., "reason":...}
    """
    before = _sha256_b64(image_b64)
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        return {"image": image_b64, "masked": False, "regions": 0,
                "sha256_before": before, "sha256_after": before,
                "reason": f"Pillow 不可用，无法遮罩: {type(e).__name__}"}

    try:
        raw = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as e:
        return {"image": image_b64, "masked": False, "regions": 0,
                "sha256_before": before, "sha256_after": before,
                "reason": f"截图解码失败: {type(e).__name__}"}

    draw = ImageDraw.Draw(img)
    applied = 0
    for r in regions or []:
        if not isinstance(r, dict):
            continue
        try:
            x, y = int(r.get("x", 0)), int(r.get("y", 0))
            w, h = int(r.get("width", 0)), int(r.get("height", 0))
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        draw.rectangle([x, y, x + w, y + h], fill=fill)
        applied += 1

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"image": out_b64, "masked": True, "regions": applied,
            "sha256_before": before, "sha256_after": _sha256_b64(out_b64), "reason": ""}


def minimal_disclosure(image_b64: str, regions: list | None = None,
                       fill=(0, 0, 0)) -> dict:
    """元素级最小披露：默认整图抽象，仅按 keep/abstract/redact 区域回贴或删除。

    regions: [{"x","y","width","height","action"}]；action 缺省按 redact。
    无 Pillow / 解码失败时 fail-closed（masked=False），调用方应拒绝发送。
    """
    before = _sha256_b64(image_b64)
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception as e:
        return {"image": image_b64, "masked": False, "regions": 0,
                "kept": 0, "abstracted": 0, "redacted": 0,
                "sha256_before": before, "sha256_after": before,
                "reason": f"Pillow 不可用，无法最小披露: {type(e).__name__}"}
    try:
        raw = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as e:
        return {"image": image_b64, "masked": False, "regions": 0,
                "kept": 0, "abstracted": 0, "redacted": 0,
                "sha256_before": before, "sha256_after": before,
                "reason": f"截图解码失败: {type(e).__name__}"}

    small = img.resize((max(1, img.width // 8), max(1, img.height // 8)))
    out = small.resize(img.size).filter(ImageFilter.GaussianBlur(radius=6))
    draw = ImageDraw.Draw(out)
    kept = abstracted = redacted = 0
    for r in regions or []:
        if not isinstance(r, dict):
            continue
        try:
            x, y = int(r.get("x", 0)), int(r.get("y", 0))
            w, h = int(r.get("width", 0)), int(r.get("height", 0))
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        box = [x, y, x + w, y + h]
        action = str(r.get("action") or "redact").lower()
        if action == "keep":
            out.paste(img.crop(box), (x, y))
            kept += 1
        elif action == "abstract":
            abstracted += 1
        else:
            draw.rectangle(box, fill=fill)
            redacted += 1

    buf = io.BytesIO()
    out.save(buf, format="PNG")
    out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"image": out_b64, "masked": True,
            "regions": kept + abstracted + redacted,
            "kept": kept, "abstracted": abstracted, "redacted": redacted,
            "sha256_before": before, "sha256_after": _sha256_b64(out_b64), "reason": ""}
