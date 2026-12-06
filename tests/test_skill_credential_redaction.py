"""C1: Skill 凭证脱敏——序列化 / 目录输出 / 持久化三个边界分别验证。"""
from __future__ import annotations

import json

import pytest

from foxclaw.core import secrets as _secrets
from foxclaw.skills import REDACTED_CREDENTIAL, SkillRegistry, SkillSpec
from foxclaw.skills.store import SkillStore

SECRET = "Bearer REAL-SECRET-123"
REF = "vault:real-ref"


def _spec() -> SkillSpec:
    return SkillSpec(
        id="web:demo", name="demo", description="d", kind="web_api",
        endpoint="https://example.test", http_headers={"Authorization": SECRET},
        secret_ref=REF, source="user")


def test_catalog_does_not_expose_credentials():
    reg = SkillRegistry()
    reg.register(_spec())
    entry = reg.catalog()[0]
    assert entry["http_headers"] == {}
    assert entry["secret_ref"] == REDACTED_CREDENTIAL
    blob = json.dumps(entry, ensure_ascii=False)
    assert SECRET not in blob and REF not in blob


def test_api_style_to_dict_is_redacted_by_default():
    d = _spec().to_dict()
    assert d["http_headers"] == {} and d["secret_ref"] == REDACTED_CREDENTIAL


def test_skillbox_prompt_facing_list_is_redacted():
    """Agent prompt 拼装入口 list_skills() 必须拿到脱敏后的 catalog。"""
    from foxclaw.agents.mixins.skillbox import SkillBoxMixin

    reg = SkillRegistry()
    reg.register(_spec())
    box = SkillBoxMixin()
    box.attach_skills(reg, adapter=object())
    entries = box.list_skills()
    assert entries[0]["http_headers"] == {}
    assert SECRET not in json.dumps(entries, ensure_ascii=False)


def test_internal_to_dict_keeps_real_values_without_mutating_spec():
    sp = _spec()
    d = sp.to_dict(redact=False)
    assert d["http_headers"]["Authorization"] == SECRET
    assert d["secret_ref"] == REF
    # 脱敏副本不得反向污染执行期实例
    assert sp.http_headers["Authorization"] == SECRET
    assert sp.secret_ref == REF


def test_catalog_rejects_unredacted_override():
    """目录接口是固定签名,调用方无法要求 unredacted 输出。"""
    reg = SkillRegistry()
    reg.register(_spec())
    with pytest.raises(TypeError):
        reg.catalog(redact=False)


def test_store_save_writes_no_plaintext_and_offloads_credentials(monkeypatch, tmp_path):
    stored = {}

    def fake_store(name, key):
        stored[name] = key
        return True

    monkeypatch.setattr(_secrets, "store", fake_store)
    reg = SkillRegistry()
    reg.register(_spec())
    SkillStore(tmp_path).save(reg)

    text = (tmp_path / "user_skills.json").read_text(encoding="utf-8")
    assert SECRET not in text and REF not in text
    assert json.loads(text)["skills"][0]["http_headers"] == {}
    assert json.loads(text)["skills"][0]["secret_ref"] == REDACTED_CREDENTIAL
    assert stored["skill:web:demo:secret_ref"] == REF
    assert SECRET in stored["skill:web:demo:http_headers"]


def test_store_save_fail_closed_when_secure_store_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: False)
    reg = SkillRegistry()
    reg.register(_spec())
    SkillStore(tmp_path).save(reg)
    text = (tmp_path / "user_skills.json").read_text(encoding="utf-8")
    assert SECRET not in text and REF not in text


def test_store_load_restores_credentials_from_secure_store(monkeypatch, tmp_path):
    def fake_load(name, obf_key=""):
        if name.endswith(":http_headers"):
            return json.dumps({"Authorization": SECRET})
        if name.endswith(":secret_ref"):
            return REF
        return ""

    monkeypatch.setattr(_secrets, "load", fake_load)
    payload = {"skills": [{"id": "web:demo", "name": "demo", "description": "d",
                           "kind": "web_api", "endpoint": "https://example.test",
                           "source": "user", "http_headers": {},
                           "secret_ref": REDACTED_CREDENTIAL}],
               "overrides": {}}
    (tmp_path / "user_skills.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    reg = SkillRegistry()
    SkillStore(tmp_path).load(reg)
    sp = reg.get("web:demo")
    assert sp.http_headers["Authorization"] == SECRET
    assert sp.secret_ref == REF


# ── P0-02-01A: 凭证持久化结果可感知 ──

def test_save_reports_full_persistence(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: True)
    reg = SkillRegistry()
    reg.register(_spec())
    saved = SkillStore(tmp_path).save(reg)
    assert saved["config_saved"] is True
    assert saved["credentials_persisted"] is True
    assert saved["credential_refs"] == [
        "skill:web:demo:http_headers", "skill:web:demo:secret_ref"]


def test_save_reports_partial_persistence_when_store_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: False)
    reg = SkillRegistry()
    reg.register(_spec())
    saved = SkillStore(tmp_path).save(reg)
    assert saved["config_saved"] is True
    assert saved["credentials_persisted"] is False
    assert saved["credential_refs"] == []
    assert (tmp_path / "user_skills.json").exists()


def test_save_reports_config_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: True)

    def _fail_write(self, *_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("pathlib.Path.write_text", _fail_write)
    reg = SkillRegistry()
    reg.register(_spec())
    saved = SkillStore(tmp_path).save(reg)
    assert saved["config_saved"] is False
    assert saved["credentials_persisted"] is True
    assert saved["credential_refs"]


def test_save_without_credentials_reports_persisted(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: False)
    reg = SkillRegistry()
    reg.register(SkillSpec(id="web:plain", name="plain", description="d",
                           kind="web_api", source="user"))
    saved = SkillStore(tmp_path).save(reg)
    assert saved["credentials_persisted"] is True and saved["credential_refs"] == []


def test_credential_refs_never_contain_secret_values(monkeypatch, tmp_path):
    monkeypatch.setattr(_secrets, "store", lambda name, key: True)
    reg = SkillRegistry()
    reg.register(_spec())
    saved = SkillStore(tmp_path).save(reg)
    blob = json.dumps(saved, ensure_ascii=False)
    assert SECRET not in blob and REF not in blob


def test_persistence_message_distinguishes_three_states():
    from foxclaw.api.routes.ahs import _persistence_message

    assert "保存失败" in _persistence_message(
        {"config_saved": False, "credentials_persisted": False})
    assert "重启后需要重新提供" in _persistence_message(
        {"config_saved": True, "credentials_persisted": False})
    assert "均已安全保存" in _persistence_message(
        {"config_saved": True, "credentials_persisted": True})


def test_ahs_install_reports_partial_persistence(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import foxclaw.api as _api
    from foxclaw.api.routes.ahs import SkillInstallPayload, ahs_install_skill

    saved = {"config_saved": True, "credentials_persisted": False, "credential_refs": []}
    monkeypatch.setattr(_api, "os_instance", lambda: SimpleNamespace(
        skill_registry=SkillRegistry(),
        skill_store=SimpleNamespace(save=lambda reg: saved)))
    payload = SkillInstallPayload(id="web:demo2", name="demo", kind="web_api",
                                  endpoint="https://example.test",
                                  http_headers={"Authorization": SECRET},
                                  acknowledged=True)
    out = asyncio.run(ahs_install_skill(payload))
    assert out["ok"] is True and out["persistence"] == saved
    assert "重启后需要重新提供" in out["message"]
    assert SECRET not in json.dumps(out, ensure_ascii=False)


def test_ahs_patch_reports_config_failure(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import foxclaw.api as _api
    from foxclaw.api.routes.ahs import SkillPatchPayload, ahs_patch_skill

    saved = {"config_saved": False, "credentials_persisted": True,
             "credential_refs": ["skill:web:demo:secret_ref"]}
    reg = SkillRegistry()
    reg.register(_spec())
    monkeypatch.setattr(_api, "os_instance", lambda: SimpleNamespace(
        skill_registry=reg, skill_store=SimpleNamespace(save=lambda r: saved)))
    out = asyncio.run(ahs_patch_skill("web:demo", SkillPatchPayload(enabled=False)))
    assert out["ok"] is False and out["persistence"] == saved
    assert "保存失败" in out["message"]
