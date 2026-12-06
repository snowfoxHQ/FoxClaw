"""用户安装技能 + 内置技能启停覆盖的持久化。知识/记忆各有真源;技能注册表原为纯内存,
本层让"安装"重启不丢。文件:<data_dir>/user_skills.json。"""
from __future__ import annotations
import json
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
        for d in data.get("skills", []):
            try:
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

    @staticmethod
    def _store_credentials(sp: SkillSpec) -> None:
        """凭证转存安全存储。store() 返回 False(无 keyring/vault)时静默放弃:
        绝不退回明文落盘;真实值仍留在当前进程的 SkillSpec 实例中供执行解析。"""
        try:
            if sp.http_headers:
                _secrets.store(f"skill:{sp.id}:http_headers",
                               json.dumps(sp.http_headers, ensure_ascii=False))
            if sp.secret_ref:
                _secrets.store(f"skill:{sp.id}:secret_ref", sp.secret_ref)
        except Exception:
            pass

    def save(self, registry: SkillRegistry):
        """把用户技能 + 被改过 enabled 的内置技能原子写回。写盘失败不抛(内存注册仍生效)。

        user_skills.json 只写脱敏副本:真实 http_headers/secret_ref 转存安全存储,
        文件里不得出现任何可还原凭证。执行路径只读 SkillSpec 实例,不受影响。
        """
        with self._lock:
            user_skills, overrides = [], {}
            for sp in registry.all_including_disabled():
                if sp.source == "user":
                    self._store_credentials(sp)
                    user_skills.append(sp.to_dict(redact=True))
                elif sp.enabled is False:
                    overrides[sp.id] = {"enabled": False}
            payload = {"skills": user_skills, "overrides": overrides}
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._path)
            except Exception:
                pass
