"""SKILL.md 指令技能持久化。<data_dir>/markdown_skills.json。"""
from __future__ import annotations
import json
import threading
from pathlib import Path
from dataclasses import fields as _fields

from .markdown_skill import MarkdownSkill, MarkdownSkillRegistry


class MarkdownStore:
    def __init__(self, data_dir):
        self._path = Path(data_dir) / "markdown_skills.json"
        self._lock = threading.Lock()

    def load(self, reg: MarkdownSkillRegistry, ledger=None):
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        allowed = {f.name for f in _fields(MarkdownSkill)}
        for d in data.get("skills", []):
            try:
                skill = MarkdownSkill(**{k: v for k, v in d.items() if k in allowed})
                sid = skill.id
                if ledger is not None and ledger.is_retired(sid):
                    continue
                from .validation import (
                    SkillValidationGate, render_skill_md, skill_content_hash,
                )
                sig = skill_content_hash(skill)
                if skill.content_hash and skill.content_hash != sig:
                    continue
                report = SkillValidationGate().validate(
                    render_skill_md(skill), skill_id=sid)
                if not report.ok:
                    continue
                if ledger is not None and skill.content_hash \
                        and not ledger.verified(sid):
                    continue
                if not skill.content_hash:
                    skill.content_hash = sig
                reg.register(skill)
            except Exception:
                continue

    def save(self, reg: MarkdownSkillRegistry):
        with self._lock:
            payload = {"skills": [s.to_dict() for s in reg.all()]}
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._path)
            except Exception:
                pass
