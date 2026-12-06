"""C5: Broker 已启用时,custom 连通性测试不得回退主进程明文密钥。"""
from __future__ import annotations

import asyncio

import foxclaw.api.routes.llm_admin as _la


class _FakeClient:
    def __init__(self, decision="DENY", reason="凭证引用不存在(llm:x)", boom=False):
        self.decision = decision
        self.reason = reason
        self.boom = boom

    def mint_proof(self, **_kwargs):
        return "proof"

    def authorize(self, _request):
        if self.boom:
            raise RuntimeError("broker 通道中断")
        return {"decision": self.decision, "reason": self.reason}


def _enable_broker(monkeypatch, client):
    monkeypatch.setattr(_la.broker_runtime, "broker_enabled", lambda: True)
    monkeypatch.setattr(_la.broker_runtime, "get_broker_client", lambda: client)


def test_missing_ref_fails_closed_instead_of_returning_none(monkeypatch):
    _enable_broker(monkeypatch, _FakeClient())
    out = _la._broker_test_custom(
        {"name": "x", "base_url": "https://example.test"}, "model-x")
    assert isinstance(out, dict) and out["ok"] is False
    assert "fail-closed" in out["error"] and "重新保存" in out["error"]


def test_authorize_exception_fails_closed(monkeypatch):
    _enable_broker(monkeypatch, _FakeClient(boom=True))
    out = _la._broker_test_custom(
        {"name": "x", "base_url": "https://example.test"}, "model-x")
    assert out["ok"] is False and "fail-closed" in out["error"]


def test_broker_disabled_still_allows_legacy_path(monkeypatch):
    monkeypatch.setattr(_la.broker_runtime, "broker_enabled", lambda: False)
    assert _la._broker_test_custom({"name": "x"}, "model-x") is None


def test_test_model_route_never_loads_plaintext_key_when_broker_on(monkeypatch):
    """管理接口路径:Broker 启用且 ref 缺失时不得触达 _secrets.load。"""
    _enable_broker(monkeypatch, _FakeClient())
    monkeypatch.setattr(_la, "_load_custom", lambda: [
        {"name": "x", "model": "model-x", "base_url": "https://example.test"}])

    def _forbid_plaintext(*_args, **_kwargs):
        raise AssertionError("Broker 启用时不得回退主进程明文密钥")

    monkeypatch.setattr(_la._secrets, "load", _forbid_plaintext)
    out = asyncio.run(_la.test_model(_la._TestReq(source="custom", name="x")))
    assert out["ok"] is False and "fail-closed" in out["error"]
