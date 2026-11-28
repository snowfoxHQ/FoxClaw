"""Grant 持久化(G2-4):Broker 重启后旧 Grant 不得「意外恢复有效」(基准 §5.2)。

落盘只存授权元数据(Grant 表),绝无凭证材料;Broker 加载时按当前时钟重算:
已过 TTL 的一律标 EXPIRED(不得作为 ACTIVE 复活),REVOKED 保持。JSON +
临时文件原子替换,进程内锁防并发写。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path


class FileGrantStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    def load_all(self) -> list:
        if not self._path.exists():
            return []
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            grants = data.get("grants") if isinstance(data, dict) else None
            return [g for g in (grants or []) if isinstance(g, dict)]
        except Exception:
            return []

    def save(self, grant: dict) -> None:
        """按 grant_id upsert(状态变更也走这里)。失败静默:持久化降级不阻塞授权。"""
        with self._lock:
            try:
                grants = {str(g.get("grant_id")): dict(g) for g in self.load_all()}
                grants[str(grant["grant_id"])] = dict(grant)
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"grants": list(grants.values())},
                               ensure_ascii=False, indent=1),
                    encoding="utf-8")
                tmp.replace(self._path)
            except Exception:
                pass
