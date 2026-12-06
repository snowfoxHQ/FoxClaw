"""C4: Google Provider 经现有 Broker 收编路径,真 key 不进主进程。"""
from __future__ import annotations

from types import SimpleNamespace

import foxclaw.core.model_router as _mr
import foxclaw.security.broker_runtime as _br
from foxclaw.core.model_router import ModelRouter


def _router():
    return ModelRouter(provider="stub")


def _enroll(monkeypatch, endpoint=None, error=None):
    monkeypatch.setattr(_br, "broker_enabled", lambda: True)

    def _ensure(_provider):
        if error:
            raise error
        return endpoint or {"api_key": "session-token", "base_url": "http://127.0.0.1:9/llm/preset:google"}

    monkeypatch.setattr(_br, "ensure_preset_upstream", _ensure)


def test_google_is_registered_in_existing_preset_path():
    assert _br._PRESET_AUTH_STYLE["google"] == "bearer"
    key, base = _br._preset_env("google")
    assert key == "" and base == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert "GOOGLE_API_KEY" in _mr._PRESET_KEY_ENVS["google"]


def test_broker_enabled_uses_proxy_client_and_erases_plaintext(monkeypatch):
    _enroll(monkeypatch)
    monkeypatch.setenv("GOOGLE_API_KEY", "real-google-key")
    router = _router()
    client, err = router._build_client("google")
    assert err == "" and client is not None
    assert client._foxclaw_broker_proxy is True
    assert client.api_key == "session-token"
    assert "GOOGLE_API_KEY" not in __import__("os").environ


def test_enroll_failure_is_fail_closed(monkeypatch):
    _enroll(monkeypatch, error=RuntimeError("broker 不可用"))
    monkeypatch.setenv("GOOGLE_API_KEY", "real-google-key")
    router = _router()
    client, err = router._build_client("google")
    assert client is None and "fail-closed" in err


def test_proxy_client_uses_openai_completion_branch(monkeypatch):
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hello"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2))
    calls = []

    def _create(**kwargs):
        calls.append(kwargs)
        return resp

    client = SimpleNamespace(
        _foxclaw_broker_proxy=True,
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    router = _router()
    out, usage = router._call_provider(
        "google", client, "gemini-1.5-pro", "sys",
        [{"role": "user", "content": "hi"}], 10)
    assert out == "hello" and usage["input_tokens"] == 1
    assert calls[0]["model"] == "gemini-1.5-pro"


def test_native_google_client_keeps_generate_content_path():
    client = SimpleNamespace(
        generate_content=lambda prompt: SimpleNamespace(text="native"))
    router = _router()
    out, usage = router._call_provider(
        "google", client, "gemini-1.5-pro", "sys",
        [{"role": "user", "content": "hi"}], 10)
    assert out == "native" and usage is None


def test_proxy_client_uses_openai_stream_branch():
    chunk = SimpleNamespace(choices=[SimpleNamespace(
        delta=SimpleNamespace(content="hi", reasoning_content=None))])
    client = SimpleNamespace(
        _foxclaw_broker_proxy=True,
        chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **_kw: iter([chunk]))))
    router = _router()
    parts = []
    yielded = []
    for text in router._stream_provider(
            "google", client, "gemini-1.5-pro", "sys", [],
            [{"role": "user", "content": "hi"}], 10, "a", parts,
            lambda: False, None):
        yielded.append(text)
    assert "".join(yielded) == "hi"
