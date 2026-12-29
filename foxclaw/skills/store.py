"""用户安装技能 + 内置技能启停覆盖的持久化。知识/记忆各有真源;技能注册表原为纯内存,
本层让"安装"重启不丢。文件:<data_dir>/user_skills.json。"""
from __future__ import annotations
import json
import sys
import threading
from pathlib import Path
from dataclasses import fields as _fields

from . import SkillSpec, SkillRegistry, REDACTED_CREDENTIAL
from ..core import secrets as _secrets


class SkillStore:
    def __init__(self, data_dir):
        self._path = Path(data_dir) / "user_skills.json"
        self._lock = threading.Lock()

    def _spec_fields(self) -> set:
        return {f.name for f in _fields(SkillSpec) if f.name != "handler"}

    def load(self, registry: SkillRegistry):
        """启动恢复:注册用户技能 + 应用内置启停覆盖。文件缺失/损坏 → 静默跳过(全新库)。"""
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        allowed = self._spec_fields()
        legacy = False
        for d in data.get("skills", []):
            try:
                if d.get("http_headers") or (d.get("secret_ref")
                                             and d.get("secret_ref") != REDACTED_CREDENTIAL):
                    legacy = True
                spec = SkillSpec(**{k: v for k, v in d.items() if k in allowed})
                spec.source = "user"
                # 文件里只有占位;先清掉,再从安全存储还原真实凭证。
                if spec.secret_ref == REDACTED_CREDENTIAL:
                    spec.secret_ref = ""
                headers, ref = "", ""
                try:
                    headers = _secrets.load(f"skill:{spec.id}:http_headers")
                    ref = _secrets.load(f"skill:{spec.id}:secret_ref")
                except Exception:
                    pass
                if headers:
                    try:
                        spec.http_headers = json.loads(headers)
                    except Exception:
                        pass
                if ref:
                    spec.secret_ref = ref
                registry.register(spec)
            except Exception:
                continue
        for sid, ov in (data.get("overrides") or {}).items():
            sp = registry.get(sid)
            if sp is not None and "enabled" in ov:
                sp.enabled = bool(ov["enabled"])
        # C7-A:历史明文凭证在被读到时迁移;无安全保管路径则保留原文件,凭证仍可用。
        if legacy:
            if _secrets.available():
                result = self.save(registry)
                print(f"[SkillStore] ✓ 历史技能凭证已迁移(refs={len(result['credential_refs'])})",
                      file=sys.stderr, flush=True)
            else:
                print("[SkillStore] ⚠ 发现历史明文技能凭证,但无可用安全保管路径;"
                      "原文件保留,凭证仍可用。", file=sys.stderr, flush=True)

    @staticmethod
    def _store_credentials(sp: SkillSpec) -> tuple[bool, list[str]]:
        """凭证转存安全存储,返回 (是否全部成功, 实际写入的引用名)。

        只认 store() 的真实返回值,不因"调用过"就判定成功;失败时绝不退回明文落盘,
        真实值仍留在当前进程的 SkillSpec 实例中供执行解析。引用名只是存储键,
        不含任何密钥或可还原的凭证值。
        """
        ok, refs = True, []
        try:
            if sp.http_headers:
                name = f"skill:{sp.id}:http_headers"
                stored = bool(_secrets.store(
                    name, json.dumps(sp.http_headers, ensure_ascii=False)))
                ok = ok and stored
                if stored:
                    refs.append(name)
            if sp.secret_ref:
                name = f"skill:{sp.id}:secret_ref"
                stored = bool(_secrets.store(name, sp.secret_ref))
                ok = ok and stored
                if stored:
                    refs.append(name)
        except Exception:
            ok = False
        return ok, refs

    def save(self, registry: SkillRegistry) -> dict:
        """把用户技能 + 被改过 enabled 的内置技能原子写回,并返回真实持久化结果。

        user_skills.json 只写脱敏副本:真实 http_headers/secret_ref 转存安全存储,
        文件里不得出现任何可还原凭证。执行路径只读 SkillSpec 实例,不受影响。

        返回三态:config_saved(配置写盘),credentials_persisted(凭证全部入安全存储),
        credential_refs(实际写入的存储键,不含值)。无凭证时凭证视为已持久化。
        """
        with self._lock:
            old_by_id = {}
            try:
                if self._path.exists():
                    old_doc = json.loads(self._path.read_text(encoding="utf-8"))
                    for row in old_doc.get("skills", []):
                        if isinstance(row, dict) and row.get("id"):
                            old_by_id[row["id"]] = row
            except Exception:
                old_by_id = {}
            user_skills, overrides = [], {}
            credentials_ok, refs = True, []
            for sp in registry.all_including_disabled():
                if sp.source == "user":
                    ok, sp_refs = self._store_credentials(sp)
                    credentials_ok = credentials_ok and ok
                    refs.extend(sp_refs)
                    redacted = sp.to_dict(redact=True)
                    if not ok and sp.id in old_by_id:
                        old = old_by_id[sp.id]
                        for field in ("http_headers", "secret_ref"):
                            prev = old.get(field)
                            if field == "http_headers" and prev:
                                redacted[field] = prev
                            elif field == "secret_ref" and prev and prev != REDACTED_CREDENTIAL:
                                redacted[field] = prev
                    user_skills.append(redacted)
                elif sp.enabled is False:
                    overrides[sp.id] = {"enabled": False}
            payload = {"skills": user_skills, "overrides": overrides}
            config_saved = False
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._path)
                config_saved = True
            except Exception:
                pass
        return {"config_saved": config_saved,
                "credentials_persisted": credentials_ok,
                "credential_refs": refs}
