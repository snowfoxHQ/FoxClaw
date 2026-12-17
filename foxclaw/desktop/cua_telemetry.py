"""六时钟遥测与内部 replay/bench 工具。

只落盘允许的元数据字段（动作/状态/哈希/耗时）；参数、原始截图、用户文本等字段
在 sanitize_record 中按白名单丢弃，绝不进入 JSONL。
"""
from __future__ import annotations

import argparse
import json
import math
import threading
import time
from collections import deque
from pathlib import Path

SIX_STAGES = ("observation", "transport", "inference", "dispatch",
              "app_response", "feedback")

_STR_LIMITS = {
    "task_id": 128, "run_id": 128, "action_id": 128, "action": 64,
    "command_type": 32, "mode": 32, "backend": 64, "model": 64,
    "status": 64, "result": 200, "error_kind": 64, "frame_id": 128,
    "plan_version": 128, "frame_sha256": 128,
}
_BOOL_FIELDS = ("confirmed", "denied")
_SUCCESS_EXCLUDED = frozenset({
    "blocked", "denied", "failed", "execution_failed", "rejected_command",
    "cancelled", "plan_stale", "validation_failed", "error", "live_inactive",
})


def _clean_text(value, limit: int) -> str:
    text = "".join(ch for ch in str(value or "") if ch >= " " and ch != "\x7f")
    text = " ".join(text.split())
    return text[:limit]


def _clean_stage_map(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out = {}
    for stage in SIX_STAGES:
        v = raw.get(stage)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out[stage] = round(float(v), 3)
        else:
            out[stage] = None
    return out


def sanitize_record(record: dict) -> dict:
    """白名单字段净化：未知字段（参数/原始帧/文本）一律丢弃。"""
    src = record if isinstance(record, dict) else {}
    out: dict = {}
    for key, limit in _STR_LIMITS.items():
        if key in src and src[key] is not None:
            out[key] = _clean_text(src[key], limit)
    for key in _BOOL_FIELDS:
        if key in src:
            out[key] = bool(src[key])
    for key in ("marks_ms", "durations_ms"):
        cleaned = _clean_stage_map(src.get(key))
        if cleaned is not None:
            out[key] = cleaned
    return out


class SixClock:
    """六阶段计时上下文；marks_ms 为相对起点的毫秒时间戳，durations_ms 为阶段耗时。"""

    def __init__(self, *, now_fn=None):
        self._now = now_fn or time.monotonic
        self._t0: float | None = None
        self._marks: dict[str, float] = {}

    def start(self, ts: float | None = None) -> "SixClock":
        self._t0 = float(self._now() if ts is None else ts)
        self._marks = {}
        return self

    def mark(self, stage: str, ts: float | None = None) -> "SixClock":
        if stage not in SIX_STAGES:
            raise ValueError(f"未知时钟阶段: {stage}")
        if self._t0 is None:
            self.start(ts)
        t = float(self._now() if ts is None else ts)
        self._marks[stage] = max(self._t0, t)
        return self

    def marks_ms(self) -> dict:
        if self._t0 is None:
            return {s: None for s in SIX_STAGES}
        return {s: (round((self._marks[s] - self._t0) * 1000.0, 3)
                    if s in self._marks else None) for s in SIX_STAGES}

    def durations_ms(self) -> dict:
        marks = self.marks_ms()
        out = {}
        prev = 0.0
        for s in SIX_STAGES:
            cur = marks.get(s)
            if cur is None:
                out[s] = None
                continue
            out[s] = round(max(0.0, cur - prev), 3)
            prev = max(prev, cur)
        return out


def record_action(telemetry, clock, *, action: str = "", command_type: str = "action",
                  task_id: str = "", run_id: str = "", action_id: str = "",
                  mode: str = "", backend: str = "", model: str = "",
                  status: str = "", result: str = "", confirmed: bool = False,
                  denied: bool = False, error_kind: str = "", frame_id: str = "",
                  plan_version: str = "", frame_sha256: str = "") -> dict | None:
    if telemetry is None:
        return None
    rec = {
        "task_id": task_id, "run_id": run_id, "action_id": action_id,
        "action": action, "command_type": command_type, "mode": mode,
        "backend": backend, "model": model, "status": status, "result": result,
        "confirmed": bool(confirmed), "denied": bool(denied),
        "error_kind": error_kind, "frame_id": frame_id,
        "plan_version": plan_version, "frame_sha256": frame_sha256,
    }
    if clock is not None:
        rec["marks_ms"] = clock.marks_ms()
        rec["durations_ms"] = clock.durations_ms()
    return telemetry.record(rec)


class CuaTelemetry:
    def __init__(self, path=None, *, max_records: int = 500, now_fn=None):
        self.path = Path(path) if path is not None and str(path) != "" else None
        self._records: deque = deque(maxlen=max(1, int(max_records)))
        self._now = now_fn or time.monotonic
        self._lock = threading.Lock()
        self.last_write_error = ""

    def clock(self) -> SixClock:
        return SixClock(now_fn=self._now)

    def record(self, record: dict) -> dict:
        rec = sanitize_record(record or {})
        with self._lock:
            self._records.append(rec)
            if self.path is not None:
                try:
                    if self.path.parent and not self.path.parent.exists():
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False,
                                           sort_keys=True) + "\n")
                except Exception as e:
                    self.last_write_error = f"{type(e).__name__}: {e}"
        return dict(rec)

    def records(self) -> list:
        with self._lock:
            return [dict(r) for r in self._records]


def _load_records(source) -> list:
    if isinstance(source, (str, Path)):
        path = Path(source)
        out = []
        if not path.exists():
            return out
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return out
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                out.append(sanitize_record(obj))
        return out
    if isinstance(source, dict):
        return [sanitize_record(source)]
    out = []
    for item in source or []:
        if isinstance(item, dict):
            out.append(sanitize_record(item))
    return out


def _total_ms(marks_ms: dict | None) -> float | None:
    if not isinstance(marks_ms, dict):
        return None
    vals = [v for v in marks_ms.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(max(vals), 3) if vals else None


def replay(source) -> dict:
    """按记录回放动作时间线（各阶段毫秒时间戳/耗时与总耗时）。"""
    records = _load_records(source)
    timeline = []
    for rec in records:
        marks = rec.get("marks_ms")
        durations = rec.get("durations_ms")
        timeline.append({
            "action_id": rec.get("action_id", ""),
            "task_id": rec.get("task_id", ""),
            "action": rec.get("action", ""),
            "mode": rec.get("mode", ""),
            "status": rec.get("status", ""),
            "confirmed": rec.get("confirmed", False),
            "denied": rec.get("denied", False),
            "marks_ms": marks,
            "durations_ms": durations,
            "total_ms": _total_ms(marks),
        })
    return {"count": len(timeline), "timeline": timeline}


def _percentile(values: list, pct: float) -> float | None:
    if not values:
        return None
    vals = sorted(float(v) for v in values)
    n = len(vals)
    if n == 1:
        return round(vals[0], 3)
    rank = max(1, min(n, math.ceil((pct / 100.0) * n)))
    return round(vals[rank - 1], 3)


def bench(source, *, stages=SIX_STAGES) -> dict:
    """固定夹具任务的分阶段 P50/P95 汇总（不预设目标倍数）。"""
    records = _load_records(source)
    n = len(records)
    stages_out = {}
    for stage in stages:
        vals = []
        for rec in records:
            dur = rec.get("durations_ms")
            v = dur.get(stage) if isinstance(dur, dict) else None
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.append(float(v))
        stages_out[stage] = {"count": len(vals), "p50": _percentile(vals, 50),
                             "p95": _percentile(vals, 95)}
    totals = []
    for rec in records:
        t = _total_ms(rec.get("marks_ms"))
        if t is not None:
            totals.append(t)
    success = 0
    for rec in records:
        status = str(rec.get("status", "")).lower()
        if rec.get("denied") is True or status in _SUCCESS_EXCLUDED:
            continue
        success += 1
    return {
        "count": n,
        "success": success,
        "success_rate": round(success / n, 4) if n else None,
        "stages_ms": stages_out,
        "total_ms": {"count": len(totals), "p50": _percentile(totals, 50),
                     "p95": _percentile(totals, 95)},
    }


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="FoxClaw CUA 遥测 replay/bench")
    parser.add_argument("command", choices=("replay", "bench"))
    parser.add_argument("path", help="本地 JSONL 遥测文件")
    args = parser.parse_args(argv)
    result = replay(args.path) if args.command == "replay" else bench(args.path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
