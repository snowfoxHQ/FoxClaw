"""受观察授权约束的连续变化帧流：租约、受控帧存储、变化门控与事件合并。

原始帧只保存在内部 FrameStore，对外只暴露元数据与哈希；未授权（deny/过期/吊销）
时采集函数零调用。变化事件只能唤醒任务重新评估，不能直接触发任何写动作。
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

from ..skills.observation import ObservationLeaseStore


def scope_capture_kwargs(scope: str) -> dict | None:
    """把观察 scope 归一为 capture 参数；未知/畸形 scope 返回 None（fail-closed）。"""
    text = str(scope or "")
    if text == "full":
        return {}
    if text.startswith("region:"):
        parts = text.split(":")
        if len(parts) != 5:
            return None
        try:
            x, y, w, h = (int(p) for p in parts[1:])
        except ValueError:
            return None
        if w <= 0 or h <= 0:
            return None
        return {"region": {"x": x, "y": y, "width": w, "height": h}}
    if text.startswith("window:"):
        target = text[len("window:"):].strip()
        return {"target": target} if target else None
    if text.startswith("app:"):
        target = text[len("app:"):].strip()
        return {"target": target} if target else None
    return None


def _image_bytes(data: str) -> bytes:
    try:
        return base64.b64decode(str(data), validate=False)
    except Exception:
        return str(data).encode("utf-8", errors="replace")


def _extract_image(res: dict) -> tuple[str, int, int, str] | None:
    image = res.get("image")
    if not isinstance(image, dict):
        return None
    data = image.get("data")
    if not isinstance(data, str) or not data.strip():
        return None
    try:
        width = int(image.get("width") or 0)
        height = int(image.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    fmt = str(image.get("format") or "png")
    return data, width, height, fmt


def _decode_image(image_b64: str):
    from io import BytesIO
    from PIL import Image
    img = Image.open(BytesIO(base64.b64decode(image_b64)))
    img.load()
    return img.convert("RGB")


def _pixel_change(prev_b64: str, cur_b64: str, width: int = 0,
                  height: int = 0) -> tuple[float, dict | None]:
    """降采样后比较像素差异，返回 (变化比例, 变化包围盒)。PIL 不可用时保守按整帧变化。"""
    full = {"x": 0, "y": 0, "width": int(width or 0), "height": int(height or 0)}
    try:
        from PIL import ImageChops, ImageStat
    except Exception:
        return 1.0, full
    try:
        prev = _decode_image(prev_b64)
        cur = _decode_image(cur_b64)
        if prev.size != cur.size:
            return 1.0, {"x": 0, "y": 0, "width": cur.width, "height": cur.height}
        orig_w, orig_h = cur.size
        prev.thumbnail((64, 64))
        cur.thumbnail((64, 64))
        diff = ImageChops.difference(prev.convert("L"), cur.convert("L"))
        mask = diff.point(lambda p: 255 if p > 16 else 0)
        bbox = mask.getbbox()
        if bbox is None:
            return 0.0, None
        score = round(float(ImageStat.Stat(mask).mean[0]) / 255.0, 4)
        sx = orig_w / float(mask.width)
        sy = orig_h / float(mask.height)
        x0 = int(bbox[0] * sx)
        y0 = int(bbox[1] * sy)
        x1 = int(round(bbox[2] * sx))
        y1 = int(round(bbox[3] * sy))
        return score, {"x": x0, "y": y0,
                       "width": max(1, x1 - x0), "height": max(1, y1 - y0)}
    except Exception:
        return 1.0, full


@dataclass
class FrameRecord:
    frame_id: str
    lease_id: str
    source: str
    scope: str
    decision_id: str
    taint: int
    captured_at: float
    monotonic: float
    width: int = 0
    height: int = 0
    format: str = "png"
    sha256: str = ""
    changed: bool = True
    heartbeat: bool = False
    change_score: float = 1.0
    change_bbox: dict | None = None
    image_b64: str = field(default="", repr=False)

    def public(self) -> dict:
        return {
            "frame_id": self.frame_id,
            "source": self.source,
            "scope": self.scope,
            "decision_id": self.decision_id,
            "taint": self.taint,
            "captured_at": self.captured_at,
            "monotonic": self.monotonic,
            "width": self.width,
            "height": self.height,
            "format": self.format,
            "sha256": self.sha256,
            "changed": self.changed,
            "heartbeat": self.heartbeat,
            "change_score": self.change_score,
            "change_bbox": dict(self.change_bbox) if self.change_bbox else None,
        }


class FrameStore:
    """内部帧句柄存储：有界、按租约可清除；对外只返回 public() 元数据。"""

    def __init__(self, max_frames: int = 16):
        self._frames: OrderedDict[str, FrameRecord] = OrderedDict()
        self._max = max(1, int(max_frames))
        self._lock = threading.Lock()

    def put(self, record: FrameRecord) -> FrameRecord:
        with self._lock:
            self._frames[record.frame_id] = record
            self._frames.move_to_end(record.frame_id)
            while len(self._frames) > self._max:
                self._frames.popitem(last=False)
        return record

    def get(self, frame_id: str) -> FrameRecord | None:
        with self._lock:
            return self._frames.get(str(frame_id or ""))

    def public(self, frame_id: str) -> dict | None:
        rec = self.get(frame_id)
        return rec.public() if rec is not None else None

    def image(self, frame_id: str) -> str:
        rec = self.get(frame_id)
        return rec.image_b64 if rec is not None else ""

    def drop_lease(self, lease_id: str) -> int:
        with self._lock:
            drop = [k for k, v in self._frames.items() if v.lease_id == lease_id]
            for k in drop:
                self._frames.pop(k, None)
        return len(drop)

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)


def _semantic_fingerprint(rec: FrameRecord) -> str:
    bbox = rec.change_bbox or {}
    raw = "{}|{}|{}|{}|{}|{}|{}".format(
        rec.source, rec.scope, bbox.get("x", 0), bbox.get("y", 0),
        bbox.get("width", 0), bbox.get("height", 0), rec.sha256[:16])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class FrameStream:
    """观察流会话：open_lease 先授权；capture_frame 生成帧/变化事件；吊销即停。"""

    def __init__(self, policy_gate, perceive, *, source: str = "screen",
                 rules=None, lease_store: ObservationLeaseStore | None = None,
                 frame_store: FrameStore | None = None, ttl: float = 60.0,
                 max_frames: int = 16, heartbeat_interval: float = 5.0,
                 change_detector=None, now_fn=None, wall_fn=None,
                 max_leases: int = 64):
        self.policy_gate = policy_gate
        self.source = source
        self._perceive = perceive
        self._rules = rules
        self.lease_store = lease_store or ObservationLeaseStore(max_leases=max_leases)
        self.store = frame_store or FrameStore(max_frames=max_frames)
        self.default_ttl = float(ttl) if float(ttl) > 0 else 60.0
        self.heartbeat_interval = max(0.0, float(heartbeat_interval))
        self._detector = change_detector
        self._now = now_fn or time.monotonic
        self._wall = wall_fn or time.time
        self._perceive_kwargs: dict[str, dict] = {}
        self._last_by_lease: dict[str, FrameRecord] = {}

    def open_lease(self, scope: str = "full", *, sensitivity: str = "sensitive",
                   ttl: float | None = None, perceive_kwargs: dict | None = None,
                   now: float | None = None) -> dict:
        kwargs = scope_capture_kwargs(scope)
        if kwargs is None:
            return {"ok": False, "denied": True, "reason": "观察范围无效"}
        if perceive_kwargs is not None:
            if not isinstance(perceive_kwargs, dict):
                return {"ok": False, "denied": True, "reason": "perceive_kwargs 必须是对象"}
            kwargs = dict(perceive_kwargs)
        ts = self._wall() if now is None else float(now)
        lease = self.lease_store.grant(
            self.policy_gate, source=self.source, scope=scope, sensitivity=sensitivity,
            rules=self._rules, ttl=self.default_ttl if ttl is None else ttl, now=ts)
        if lease is None:
            return {"ok": False, "denied": True, "reason": "观察授权被拒绝"}
        self._perceive_kwargs[lease.lease_id] = kwargs
        meta = lease.public()
        return {"ok": True, "lease": meta, **meta}

    def refresh_lease(self, lease_id: str, ttl: float | None = None) -> dict:
        lease = self.lease_store.refresh(
            lease_id, ttl=self.default_ttl if ttl is None else ttl, now=self._wall())
        if lease is None:
            return {"ok": False, "denied": True, "reason": "租约不存在或已失效"}
        meta = lease.public()
        return {"ok": True, "lease": meta, **meta}

    def revoke_lease(self, lease_id: str) -> bool:
        ok = self.lease_store.revoke(lease_id)
        self._cleanup_lease(lease_id)
        return ok

    def revoke_all(self) -> int:
        n = self.lease_store.revoke_all()
        self.store.clear()
        self._perceive_kwargs.clear()
        self._last_by_lease.clear()
        return n

    def lease_valid(self, lease_id: str) -> bool:
        return self.lease_store.get(lease_id, now=self._wall()) is not None

    def _cleanup_lease(self, lease_id: str) -> None:
        self._perceive_kwargs.pop(lease_id, None)
        self._last_by_lease.pop(lease_id, None)
        self.store.drop_lease(lease_id)

    async def capture_frame(self, lease_id: str, *, force: bool = False) -> FrameRecord | None:
        lease = self.lease_store.get(lease_id, now=self._wall())
        if lease is None:
            self._cleanup_lease(lease_id)
            return None
        kwargs = self._perceive_kwargs.get(lease_id, {})
        try:
            res = self._perceive(**kwargs)
            if inspect.isawaitable(res):
                res = await res
        except Exception:
            return None
        if not isinstance(res, dict) or not res.get("ok"):
            return None
        extracted = _extract_image(res)
        if extracted is None:
            return None
        data, width, height, fmt = extracted
        if self.lease_store.get(lease_id, now=self._wall()) is None:
            self._cleanup_lease(lease_id)
            return None
        sha = hashlib.sha256(_image_bytes(data)).hexdigest()
        prev = self._last_by_lease.get(lease_id)
        changed = prev is None or prev.sha256 != sha
        mono = float(self._now())
        if not changed and not force:
            if prev is not None and (mono - prev.monotonic) < self.heartbeat_interval:
                return None
        if changed and prev is not None:
            if self._detector is not None:
                score, bbox = self._detector(prev.image_b64, data, width, height)
            else:
                score, bbox = _pixel_change(prev.image_b64, data, width, height)
        elif changed:
            score, bbox = 1.0, {"x": 0, "y": 0, "width": width, "height": height}
        else:
            score, bbox = 0.0, None
        heartbeat = not changed
        rec = FrameRecord(
            frame_id="f_" + uuid.uuid4().hex,
            lease_id=lease.lease_id, source=self.source, scope=lease.scope,
            decision_id=lease.decision_id, taint=lease.taint,
            captured_at=float(self._wall()), monotonic=mono,
            width=width, height=height, format=fmt, sha256=sha,
            changed=changed, heartbeat=heartbeat,
            change_score=float(score), change_bbox=bbox, image_b64=data)
        self.store.put(rec)
        self._last_by_lease[lease.lease_id] = rec
        return rec

    def latest_frame_id(self, lease_id: str) -> str:
        rec = self._last_by_lease.get(str(lease_id or ""))
        return rec.frame_id if rec is not None else ""

    def resolve_authorized_frame(self, frame_id: str, decision_id: str = "") -> FrameRecord | None:
        rec = self.store.get(frame_id)
        if rec is None:
            return None
        if self.lease_store.get(rec.lease_id, now=self._wall()) is None:
            return None
        if decision_id and rec.decision_id != str(decision_id):
            return None
        return rec

    def make_gate_event(self, record: FrameRecord | None, *,
                        semantic_fingerprint: str = "",
                        trigger_reason: str = "screen_changed") -> dict | None:
        if record is None or record.heartbeat or not record.changed:
            return None
        fp = semantic_fingerprint or _semantic_fingerprint(record)
        return {
            "check": "observe.change",
            "ref": record.frame_id,
            "reason": trigger_reason,
            "status": "CHANGE",
            "source": record.source,
            "scope": record.scope,
            "trigger_reason": trigger_reason,
            "frame_id": record.frame_id,
            "semantic_fingerprint": fp,
            "decision_id": record.decision_id,
            "ts": record.captured_at,
        }


class ChangeGate:
    """变化事件合并与确定性唤醒：只唤醒“等待外部变化”的任务，不直接写操作。"""

    def __init__(self):
        self._seen: set[tuple] = set()

    def reset(self) -> None:
        self._seen.clear()

    def consume(self, event: dict | None, *, waiting: bool,
                authorized: bool) -> dict | None:
        if not isinstance(event, dict):
            return None
        if not authorized or not waiting:
            return None
        if event.get("heartbeat") or not event.get("frame_id"):
            return None
        if event.get("status") != "CHANGE":
            return None
        key = (event.get("source"), event.get("scope"),
               event.get("semantic_fingerprint"))
        if key in self._seen:
            return None
        self._seen.add(key)
        return {"action": "reevaluate_subgoal", "reason": "screen_change",
                "event": dict(event)}
