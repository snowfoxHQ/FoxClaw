"""MCP server 配置持久化：文件 <data_dir>/mcp_servers.json。

主进程不解密、不持有 MCP headers：守门人模式下 headers 仅在接入调用那一次经手并
推给守门人，发现与调用均走守门人代执行；无守门人时带 headers 的 server 由 API 层
拒绝，无凭证的公开 server 仍可本地直连。旧格式明文 headers 按原样兼容读取，本模块
不写入任何可还原凭证。
"""
from __future__ import annotations
import json
import sys
import threading
from pathlib import Path

from ..core import secrets as _secrets


class McpStore:
    def __init__(self, data_dir):
        self._path = Path(data_dir) / "mcp_servers.json"
        self._lock = threading.Lock()

    def load(self) -> list:
        if not self._path.exists():
            return []
        try:
            servers = json.loads(self._path.read_text(encoding="utf-8")).get("servers", [])
            legacy = 0
            for s in servers:
                # 不再从 keyring 解密还原 headers；需要凭证的 server 由守门人侧持有。
                if s.get("headers") and not s.get("headers_kr"):
                    legacy += 1
                s.pop("headers_kr", None)
            if legacy:
                print(f"[McpStore] ⚠ 发现 {legacy} 条历史明文 MCP headers(仅计数,不回显值);"
                      "仍按兼容路径读取,守门人模式下重新接入即完成迁移。",
                      file=sys.stderr, flush=True)
            return servers
        except Exception:
            return []

    def migrate_legacy_headers(self, servers: list) -> dict:
        """历史明文 headers 双写进安全存储，仅作迁移准备。

        配置里的 headers 原样保留并仍为运行时凭证源；成功后原子写入 headers_ref 标记。"""
        stored = failed = 0
        for s in servers:
            sid = str(s.get("id") or "")
            headers = s.get("headers")
            if not sid or not headers or s.get("headers_ref"):
                continue
            ref = f"mcp:{sid}:headers"
            try:
                ok = bool(_secrets.store(ref, json.dumps(headers, ensure_ascii=False)))
            except Exception:
                ok = False
            if ok:
                s["headers_ref"] = ref
                stored += 1
            else:
                failed += 1
        if stored:
            with self._lock:
                try:
                    doc = json.loads(self._path.read_text(encoding="utf-8")) \
                        if self._path.exists() else {}
                    doc["servers"] = servers
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self._path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
                    tmp.replace(self._path)
                except Exception:
                    pass
        if failed:
            print(f"[McpStore] ⚠ {failed} 条历史 headers 双写安全存储失败;"
                  "原配置继续作为运行时凭证源。", file=sys.stderr, flush=True)
        return {"stored": stored, "failed": failed}

    def save(self, servers: list):
        with self._lock:
            try:
                out: list = []
                for s in servers:
                    entry = dict(s)
                    had_headers = bool(entry.get("headers"))
                    entry.pop("headers_kr", None)
                    if had_headers and not entry.get("headers_ref"):
                        entry.pop("headers", None)
                        print("[McpStore] ⚠ MCP headers 不落主进程配置(fail-closed);"
                              "凭证须经守门人 mcp_register 注入,调用走 mcp_call 代执行。",
                              file=sys.stderr, flush=True)
                    out.append(entry)
                # keep 为空:历史 headers_kr 对应的 keyring 条目一律清理,不留孤儿凭证。
                self._cleanup_stale_entries([])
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
                # B1:安全存储引用(mcp:<id>:headers)由迁移流程管理,不在此清理。
                if s.get("headers_ref"):
                    continue
                if s.get("headers_kr") and sid and sid not in keep:
                    _secrets.delete(f"mcp:{sid}")
        except Exception:
            pass
