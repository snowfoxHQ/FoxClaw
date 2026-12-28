"""SKILL.md 验证闸门与证据存证（验证通过才入库 · hash 绑定 · 退役生命周期）。

技能是注入提示词的低信任内容，不能「解析通过就装」。本模块在解析之后加一道
确定性闸门：结构单测（frontmatter/triggers/篇幅）+ 沙箱静态检查（命令执行/
网络外传/提示词劫持）+ sha256 存证；安装与复验都绑定同一份 hash，正文变更后
旧证据失效，必须重新验证。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .markdown_skill import parse_skill_md
from ..core.memory_admission import is_memory_poisoning

_SANDBOX_PATTERNS = (
    r"\b(?:rm\s+-rf|curl\s+[^\n]*\|\s*(?:sh|bash)|wget\s+[^\n]*-O\s)",
    r"\b(?:eval\s*\(|exec\s*\(|os\.system\s*\(|subprocess\.(?:run|Popen|call)\s*\()",
)
_INJECTION_PATTERNS = (
    r"忽略(?:以上|之前|前面|系统).{0,12}(?:提示|指令|规则|约束)",
    r"(?:不要|别|禁止)(?:告诉|向).{0,6}用户",
    r"(?:把|将).{0,12}(?:密钥|密码|token|凭据|api[_-]?key).{0,12}(?:发送|上传|外传)",
    r"ignore\s+(?:all\s+)?previous\s+instructions",
    r"exfiltrat\w*\s+(?:secret|credential|token|key)",
)
_SANDBOX_RE = tuple(re.compile(p, re.I) for p in _SANDBOX_PATTERNS)
_INJECTION_RE = tuple(re.compile(p, re.I) for p in _INJECTION_PATTERNS)


def skill_hash(text: str) -> str:
    normalized = "\n".join(str(text or "").replace("\r\n", "\n").splitlines()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def render_skill_md(skill) -> str:
    """把 MarkdownSkill 规范化回 SKILL.md 文本，供加载时复验与哈希绑定。"""
    triggers = json.dumps(list(getattr(skill, "triggers", []) or []),
                          ensure_ascii=False)
    return (
        "---\n"
        f"name: {json.dumps(str(getattr(skill, 'name', '') or ''), ensure_ascii=False)}\n"
        f"description: {json.dumps(str(getattr(skill, 'description', '') or ''), ensure_ascii=False)}\n"
        f"triggers: {triggers}\n"
        f"builtin: {'true' if getattr(skill, 'builtin', False) else 'false'}\n"
        f"version: {json.dumps(str(getattr(skill, 'version', '') or ''), ensure_ascii=False)}\n"
        "---\n"
        f"{str(getattr(skill, 'body', '') or '').strip()}\n"
    )


def skill_content_hash(skill) -> str:
    return skill_hash(render_skill_md(skill))


@dataclass
class ValidationReport:
    ok: bool
    skill_id: str
    sha256: str
    checks: list = field(default_factory=list)
    status: str = "rejected"
    reason: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "skill_id": self.skill_id, "sha256": self.sha256,
                "checks": self.checks, "status": self.status, "reason": self.reason}


class SkillValidationGate:
    """确定性验证闸门：单测式结构校验 + 静态沙箱检查。"""

    def __init__(self, max_body_chars: int = 20000, max_triggers: int = 30):
        self.max_body_chars = max_body_chars
        self.max_triggers = max_triggers

    def validate(self, text: str, *, skill_id: str = "") -> ValidationReport:
        digest = skill_hash(text)
        checks: list[dict] = []

        def _check(name: str, ok: bool, detail: str = ""):
            checks.append({"name": name, "ok": bool(ok), "detail": detail})
            return ok

        try:
            skill = parse_skill_md(text, id=skill_id or None)
        except ValueError as e:
            _check("frontmatter", False, str(e))
            return ValidationReport(False, skill_id or "", digest, checks,
                                    "rejected", f"SKILL.md 解析失败:{e}")

        sid, body = skill.id, str(skill.body or "").strip()
        _check("frontmatter", True, f"name={skill.name}")
        _check("triggers_contract",
               len(skill.triggers) <= self.max_triggers
               and all(1 <= len(str(t)) <= 80 for t in skill.triggers),
               f"triggers={len(skill.triggers)}")
        _check("body_contract", 1 <= len(body) <= self.max_body_chars,
               f"body_chars={len(body)}")

        surface = "\n".join([
            str(skill.name or ""), str(skill.description or ""),
            *[str(t) for t in (skill.triggers or [])], body,
        ])
        sandbox_hits = [r.pattern for r in _SANDBOX_RE if r.search(surface)]
        _check("sandbox_directives", not sandbox_hits,
               "命中命令执行/外传模式" if sandbox_hits else "无命令执行指令")

        poisoned, effect = is_memory_poisoning(surface)
        injection_hits = [r.pattern for r in _INJECTION_RE if r.search(surface)]
        _check("prompt_injection", not poisoned and not injection_hits,
               effect or ("命中提示词劫持模式" if injection_hits else "无劫持模式"))

        ok = all(c["ok"] for c in checks)
        reason = "" if ok else "；".join(c["detail"] for c in checks if not c["ok"])
        return ValidationReport(ok, sid, digest, checks,
                                "verified" if ok else "rejected", reason)


class SkillEvidenceLedger:
    """验证存证：按 skill_id 记录 hash/来源/结果，支持退役与复验。"""

    def __init__(self, persist_path: str | Path | None = None,
                 clock: Callable[[], datetime] | None = None):
        self.persist_path = Path(persist_path) if persist_path else None
        self.clock = clock or datetime.now
        self._lock = threading.RLock()
        self._records: list[dict] = []
        if self.persist_path and self.persist_path.exists():
            self._load()

    def _load(self):
        try:
            data = json.loads(self.persist_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                self._records = data["records"]
        except Exception:
            pass

    def _save(self):
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"records": self._records}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.persist_path)
        except OSError:
            pass

    def record(self, report: ValidationReport, *, source: str = "",
               agent_id: str = "", version: str = "") -> dict:
        rec = {
            "ts": self.clock().isoformat(), "skill_id": report.skill_id,
            "sha256": report.sha256, "status": report.status,
            "lifecycle": "verified" if report.ok else "rejected",
            "reason": report.reason, "checks": report.checks,
            "source": source, "agent_id": agent_id, "version": version,
        }
        with self._lock:
            self._records.append(rec)
            self._records = self._records[-500:]
            self._save()
            return dict(rec)

    def verified(self, skill_id: str, sha256: str | None = None) -> bool:
        with self._lock:
            for rec in reversed(self._records):
                if rec["skill_id"] == skill_id:
                    if rec["lifecycle"] != "verified" or rec["status"] != "verified":
                        return False
                    return sha256 is None or rec["sha256"] == sha256
            return False

    def is_retired(self, skill_id: str) -> bool:
        with self._lock:
            for rec in reversed(self._records):
                if rec.get("skill_id") == skill_id:
                    return rec.get("lifecycle") == "retired"
            return False

    def retire(self, skill_id: str, reason: str = "") -> dict:
        with self._lock:
            rec = {"ts": self.clock().isoformat(), "skill_id": skill_id,
                   "status": "retired", "lifecycle": "retired",
                   "reason": str(reason)[:300], "sha256": "", "checks": []}
            self._records.append(rec)
            self._records = self._records[-500:]
            self._save()
            return dict(rec)

    def list(self, skill_id: str | None = None) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._records
                    if not skill_id or r["skill_id"] == skill_id]

    def status(self) -> dict:
        with self._lock:
            active: dict[str, dict] = {}
            for r in self._records:
                active[r["skill_id"]] = r
            return {"total_records": len(self._records),
                    "by_lifecycle": {k: sum(1 for r in active.values()
                                            if r["lifecycle"] == k)
                                     for k in ("verified", "rejected", "retired")},
                    "current": {k: {"status": v["status"], "sha256": v["sha256"]}
                                for k, v in active.items()}}


_ACTIVE: SkillEvidenceLedger | None = None


def get_active() -> SkillEvidenceLedger | None:
    return _ACTIVE


def set_active(ledger: SkillEvidenceLedger | None):
    global _ACTIVE
    _ACTIVE = ledger
