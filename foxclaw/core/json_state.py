"""本地 JSON 状态文件的原子读写助手。"""
from __future__ import annotations

import json
from pathlib import Path


def load_json_state(path: Path, state: dict) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in state:
                if key in data:
                    state[key] = data[key]
    except Exception:
        pass


def save_json_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
