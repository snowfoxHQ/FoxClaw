"""MCP server 配置持久化。文件 <data_dir>/mcp_servers.json。

【P-Muse·第4步·安全边界】守门人模式(FOXCLAW_GUARDIAN=1)下,主进程只把
非敏感元数据(id/name/url/transport)写进这里,headers 凭证只在守门人进程。
回退路径(FOXCLAW_GUARDIAN=0,进程内直连)没有守门人保护,headers 的保管由
本模块承担(凭证隔离基准 §3.2/§4:落盘文件不持有可还原凭证):

- OS 凭据库可用:headers 存 keyring(`core.secrets`,键名 `mcp:<id>`),JSON 里
  只留 `headers_kr: True` 标记;`load()` 时从 keyring 还原,运行时无感知。
- 凭据库不可用且 `FOXCLAW_ALLOW_OBF_SECRETS=1`:沿用旧回退,headers 随配置
  明文落盘并打印告警(无凭据库的 headless 环境的显式 opt-in)。
- 凭据库不可用且未 opt-in:**不持久化 headers**(fail-closed),打印告警。
  当前进程内连接仍可用(内存里有),但重启后需重新配置凭证。

旧格式兼容:已存在的明文 headers(无 `headers_kr` 标记)照常读取;下次 save
时按上述规则迁移。server 被移除/改配置后,keyring 中不再被引用的条目会被
`_cleanup_stale_entries` 清掉,不留孤儿凭证。

【保质期】`FOXCLAW_ALLOW_OBF_SECRETS` 是迁移期阀门(与 llm_admin._save_key
同款):凭证隔离基准 §8.2 的后续增强(独立低权限服务账户/等价的跨平台安全
存储)在 foxclaw 落地、headless 环境有了真正的安全存储路径后,本开关连同
回退分支、tests/conftest.py 的放开与 test_secrets.py 的 opt-in 用例一并删除。
"""
from __future__ import annotations
import json
import os
import sys
import threading
from pathlib import Path

from ..core import secrets as _secrets


def _allow_obf_fallback() -> bool:
    return os.environ.get("FOXCLAW_ALLOW_OBF_SECRETS", "") == "1"


class McpStore:
    def __init__(self, data_dir):
        self._path = Path(data_dir) / "mcp_servers.json"
        self._lock = threading.Lock()

    def load(self) -> list:
        if not self._path.exists():
            return []
        try:
            servers = json.loads(self._path.read_text(encoding="utf-8")).get("servers", [])
            for s in servers:
                if not s.get("headers_kr"):
                    continue
                s.pop("headers_kr", None)
                raw = _secrets.load(f"mcp:{s.get('id') or ''}")
                if raw:
                    try:
                        s["headers"] = json.loads(raw)
                    except Exception:
                        pass
            return servers
        except Exception:
            return []

    def save(self, servers: list):
        with self._lock:
            try:
                stashed: list[str] = []
                out: list = []
                for s in servers:
                    entry = dict(s)
                    headers = dict(entry.get("headers") or {})
                    sid = str(entry.get("id") or "")
                    if headers and sid and _secrets.store(f"mcp:{sid}", json.dumps(headers)):
                        # 凭据库接管:JSON 里不再有任何可还原凭证。
                        entry.pop("headers", None)
                        entry["headers_kr"] = True
                        stashed.append(sid)
                    elif headers:
                        if _allow_obf_fallback():
                            print("[McpStore] ⚠ 凭据库不可用且已显式 opt-in,headers "
                                  f"将明文落盘到 {self._path.name}。",
                                  file=sys.stderr, flush=True)
                            entry["headers_kr"] = False
                        else:
                            print("[McpStore] ⚠ 凭据库不可用,headers 不持久化"
                                  "(fail-closed);当前进程内连接仍可用,重启后"
                                  "需重新配置凭证。",
                                  file=sys.stderr, flush=True)
                            entry.pop("headers", None)
                            entry["headers_kr"] = False
                    out.append(entry)
                self._cleanup_stale_entries(stashed)
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"servers": out}, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._path)
            except Exception:
                pass

    def _cleanup_stale_entries(self, keep: list[str]) -> None:
        """server 被移除/改配置后,清掉 keyring 里不再被引用的 headers 条目。"""
        if not self._path.exists():
            return
        try:
            old = json.loads(self._path.read_text(encoding="utf-8")).get("servers", [])
            for s in old:
                sid = str(s.get("id") or "")
                if s.get("headers_kr") and sid and sid not in keep:
                    _secrets.delete(f"mcp:{sid}")
        except Exception:
            pass
