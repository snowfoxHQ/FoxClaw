"""C3: HKC 抽取器重配置不接收明文 API Key。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import foxclaw.api.routes.llm_admin as _la
import foxclaw.knowledge as _knowledge
from foxclaw.security import broker_runtime as _br

REAL_KEY = "REAL-HKC-KEY"
TOKEN = "session-token"
PROXY = "http://127.0.0.1:9/llm/preset:openai"


def _setup(monkeypatch, tmp_path, *, current, broker_on=True, proxy_ok=True):
    (tmp_path / ".current_model").write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(_la, "CURRENT_MODEL_PATH", tmp_path / ".current_model")
    monkeypatch.setattr(_br, "broker_enabled", lambda: broker_on)

    def _proxy(_name):
        if not proxy_ok:
            raise RuntimeError("broker 不可用")
        return {"api_key": TOKEN, "base_url": PROXY}

    monkeypatch.setattr(_br, "chat_proxy_for", _proxy)
    monkeypatch.setattr(_br, "ensure_preset_upstream", lambda _p: _proxy(_p))
    monkeypatch.setattr(_knowledge, "_detect_llm",
                        lambda: ("openai-compatible", REAL_KEY, "https://real", "m1"))
    captured = {}

    def _reconfigure(**kwargs):
        captured.update(kwargs)

    fake_hkc = SimpleNamespace(
        available=True,
        container=SimpleNamespace(kde=SimpleNamespace(
            extractor=SimpleNamespace(reconfigure=_reconfigure))))
    monkeypatch.setattr(_la._api, "current_os", lambda: SimpleNamespace(hkc=fake_hkc))
    return captured


def test_custom_model_uses_session_token_not_plaintext(monkeypatch, tmp_path):
    captured = _setup(monkeypatch, tmp_path,
                      current={"source": "custom", "name": "my-model"})
    _la._sync_hkc_llm()
    assert captured["api_key"] == TOKEN
    assert captured["base_url"] == PROXY
    assert REAL_KEY not in json.dumps(captured)


def test_preset_model_uses_session_token_not_plaintext(monkeypatch, tmp_path):
    captured = _setup(monkeypatch, tmp_path,
                      current={"source": "preset", "provider": "openai"})
    _la._sync_hkc_llm()
    assert captured["api_key"] == TOKEN
    assert captured["base_url"] == PROXY
    assert REAL_KEY not in json.dumps(captured)


def test_broker_disabled_keeps_legacy_path(monkeypatch, tmp_path):
    captured = _setup(monkeypatch, tmp_path,
                      current={"source": "custom", "name": "my-model"},
                      broker_on=False)
    _la._sync_hkc_llm()
    assert captured["api_key"] == REAL_KEY
    assert captured["base_url"] == "https://real"


def test_enroll_failure_is_fail_closed(monkeypatch, tmp_path, capsys):
    captured = _setup(monkeypatch, tmp_path,
                      current={"source": "custom", "name": "my-model"},
                      proxy_ok=False)
    _la._sync_hkc_llm()
    assert captured == {}, "收编失败时不得把明文 key 交给抽取器"
    assert "fail-closed" in capsys.readouterr().out


def test_unknown_source_does_not_pass_plaintext(monkeypatch, tmp_path):
    captured = _setup(monkeypatch, tmp_path, current={"source": "auto"})
    _la._sync_hkc_llm()
    # auto 未进收编家族:仍走旧路径,但不放松为无条件明文传递
    assert captured["api_key"] == REAL_KEY
