"""C3-Startup: HKC 启动装配不接收明文 API Key。"""
from __future__ import annotations

import json
import sys
import types

import foxclaw.api.routes.llm_admin as _la
import foxclaw.knowledge as _k
from foxclaw.security import broker_runtime as _br

REAL_KEY = "REAL-STARTUP-KEY"
TOKEN = "startup-session-token"
PROXY = "http://127.0.0.1:9/llm/preset:openai"


def _fake_hkc(monkeypatch, captured):
    """用轻量替身替换 hkc_api / hkc_sdk,只验证凭证装配,不碰 SQLite 与模型。"""
    class _FakeContainer:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self._embedding_name = "stub"

        def assemble(self):
            return self

        def close(self):
            pass

    container_mod = types.ModuleType("hkc_api.container")
    container_mod.HKCContainer = _FakeContainer
    container_mod._container = None
    api_mod = types.ModuleType("hkc_api")
    api_mod.container = container_mod
    sdk_mod = types.ModuleType("hkc_sdk")
    sdk_mod.connect = lambda container=None: object()

    monkeypatch.setitem(sys.modules, "hkc_api", api_mod)
    monkeypatch.setitem(sys.modules, "hkc_api.container", container_mod)
    monkeypatch.setitem(sys.modules, "hkc_sdk", sdk_mod)
    monkeypatch.setattr(_k, "_ensure_hkc_importable", lambda: True)


def _setup(monkeypatch, tmp_path, captured, *, current, broker_on=True, proxy_ok=True):
    (tmp_path / ".current_model").write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(_br, "broker_enabled", lambda: broker_on)

    def _proxy(_name):
        if not proxy_ok:
            raise RuntimeError("broker 不可用")
        return {"api_key": TOKEN, "base_url": PROXY}

    monkeypatch.setattr(_br, "chat_proxy_for", _proxy)
    monkeypatch.setattr(_br, "ensure_preset_upstream", lambda _p: _proxy(_p))
    monkeypatch.setattr(
        _k, "_detect_llm",
        lambda api_key=None: ("openai-compatible", REAL_KEY, "https://real", "m1"),
    )
    _fake_hkc(monkeypatch, captured)


def test_custom_model_uses_session_token_not_plaintext(monkeypatch, tmp_path):
    captured = {}
    _setup(monkeypatch, tmp_path, captured,
           current={"source": "custom", "name": "my-model"})
    assert _k.init_hkc(tmp_path) is not None
    assert captured["llm_api_key"] == TOKEN
    assert captured["llm_base_url"] == PROXY
    assert REAL_KEY not in json.dumps(captured)


def test_preset_model_uses_session_token_not_plaintext(monkeypatch, tmp_path):
    captured = {}
    _setup(monkeypatch, tmp_path, captured,
           current={"source": "preset", "provider": "openai"})
    assert _k.init_hkc(tmp_path) is not None
    assert captured["llm_api_key"] == TOKEN
    assert captured["llm_base_url"] == PROXY
    assert REAL_KEY not in json.dumps(captured)


def test_broker_disabled_keeps_legacy_path(monkeypatch, tmp_path):
    captured = {}
    _setup(monkeypatch, tmp_path, captured,
           current={"source": "custom", "name": "my-model"}, broker_on=False)
    assert _k.init_hkc(tmp_path) is not None
    assert captured["llm_api_key"] == REAL_KEY
    assert captured["llm_base_url"] == "https://real"


def test_startup_enroll_failure_is_fail_closed(monkeypatch, tmp_path, capsys):
    captured = {}
    _setup(monkeypatch, tmp_path, captured,
           current={"source": "custom", "name": "my-model"}, proxy_ok=False)
    assert _k.init_hkc(tmp_path) is not None
    assert captured["llm_api_key"] is None, "启动收编失败时不得把明文 key 交给容器"
    assert REAL_KEY not in json.dumps(captured)
    assert "fail-closed" in capsys.readouterr().out


def test_unknown_source_keeps_legacy_path(monkeypatch, tmp_path):
    captured = {}
    _setup(monkeypatch, tmp_path, captured, current={"source": "auto"})
    assert _k.init_hkc(tmp_path) is not None
    assert captured["llm_api_key"] == REAL_KEY


def test_reconfigure_delegates_to_shared_helper(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(_k, "_broker_llm_endpoint",
                        lambda data_dir: calls.append(data_dir) or (TOKEN, PROXY))
    monkeypatch.setattr(_la, "CURRENT_MODEL_PATH", tmp_path / ".current_model")
    assert _la._hkc_broker_endpoint() == (TOKEN, PROXY)
    assert calls == [tmp_path], "重配置路径必须复用同一 helper,不得另写一份收编逻辑"
