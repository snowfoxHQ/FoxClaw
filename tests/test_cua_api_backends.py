"""具体 CUA 后端 + 后端驱动引擎：opt-in 外发、遮罩、路由、审计、两阶段兼容。"""
import base64
import io

from foxclaw.desktop.cua_backends import BackendRegistry, TIER_LOCAL, TIER_STRONGEST
from foxclaw.desktop.cua_api_backends import build_backend, default_registry
from foxclaw.desktop.cua_backend_engine import BackendEngine


def _png() -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), (9, 9, 9)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class Caller:
    def __init__(self, reply='[{"action":"click","x":1,"y":2}]'):
        self.reply = reply
        self.calls = []

    def __call__(self, system, messages, images=None):
        self.calls.append((system, messages, images))
        return self.reply


def test_local_backend_no_cloud_needed():
    b = build_backend("local", Caller(), allow_cloud=False)
    acts = b.decide(_png(), "打开设置")
    assert [a.type for a in acts] == ["mouse:click"]
    assert b.meta.local and b.meta.tier == TIER_LOCAL


def test_closed_backend_refuses_when_not_opted_in():
    b = build_backend("claude-cua", Caller(), allow_cloud=False)
    acts = b.decide(_png(), "打开设置")
    assert acts == []
    caller = b._caller
    assert caller.calls == []  # 未外发：根本没调用模型


def test_closed_backend_opt_in_sends_masked_and_auditable(monkeypatch):
    caller = Caller('[{"action":"type","text":"ok"}]')
    regions = [{"x": 0, "y": 0, "width": 10, "height": 10}]
    b = build_backend("gpt-cua", caller, allow_cloud=True, sensitive_regions=regions)
    acts = b.decide(_png(), "查询天气")
    assert [a.type for a in acts] == ["keyboard:type"]
    assert len(caller.calls) == 1
    sent = caller.calls[0][2][0]["data"]  # 实际发给模型的图
    from PIL import Image
    img = Image.open(io.BytesIO(base64.b64decode(sent))).convert("RGB")
    assert img.getpixel((5, 5)) == (0, 0, 0)  # 遮罩生效后才发送


def test_unknown_backend_fail_closed():
    assert build_backend("nope", Caller()) is None


def test_default_registry_cloud_off_has_only_local(monkeypatch):
    monkeypatch.delenv("FOXCLAW_CUA_ALLOW_CLOUD", raising=False)
    reg = default_registry(Caller(), allow_cloud=False)
    assert reg.names() == ["local"]


def test_default_registry_cloud_on_includes_closed():
    reg = default_registry(Caller(), allow_cloud=True)
    assert "local" in reg.names() and "claude-cua" in reg.names()


def test_default_registry_provider_registers_domestic_backend():
    reg = default_registry(Caller(), allow_cloud=True, provider="deepseek")
    assert reg.names() == ["deepseek-cua"]
    meta = reg.get("deepseek-cua").meta
    assert meta.endpoint == "https://api.deepseek.com" and meta.tier == TIER_STRONGEST
    assert default_registry(Caller(), allow_cloud=True,
                            provider="qwen").names() == ["qwen-cua"]
    assert default_registry(Caller(), allow_cloud=True, provider="local").names() == ["local"]
    assert build_backend("glm-cua", Caller()) is not None
    assert build_backend("kimi-cua", Caller()) is not None
    qreg = default_registry(Caller(), allow_cloud=True, provider="qwen",
                            backend_model="qwen3-vl-plus")
    assert qreg.get("qwen-cua")._model == "qwen3-vl-plus"


def test_router_provider_override_isolated_from_main_provider(tmp_path, monkeypatch):
    from foxclaw.core.model_router import ModelRouter

    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY",
              "LLM_API_KEY", "LLM_BASE_URL", "FOXCLAW_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-qwen-test")
    monkeypatch.setenv("FOXCLAW_DATA_DIR", str(tmp_path))
    router = ModelRouter()
    assert router.provider == "deepseek"
    calls = []

    def fake(*args):
        calls.append(args)
        return "OK", None

    router._call_provider = fake
    out = router.complete(
        "sys", [{"role": "user", "content": "hi"}],
        model="qwen3.7-plus", provider_override="qwen",
        images=[{"media_type": "image/png", "data": "abc"}])
    assert out == "OK"
    assert router.provider == "deepseek"  # 主 provider 不被切换
    assert calls and calls[0][0] == "qwen" and calls[0][2] == "qwen3.7-plus"
    assert calls[0][6] == [{"media_type": "image/png", "data": "abc"}]

    # 指定 provider 缺凭证时 fail-closed，不静默回退主 provider
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    router2 = ModelRouter()
    router2._call_provider = fake
    calls.clear()
    bad = router2.complete("sys", [{"role": "user", "content": "hi"}],
                           provider_override="qwen")
    assert "全部模型失败" in bad and calls == []

    # stream 同样支持 provider_override，且缺凭证时不回退主 provider
    seen_stream = []

    def stream_ok(provider, client, model, *args, **kwargs):
        seen_stream.append(provider)
        yield "stream-ok"

    router._get_client = lambda p: object() if p == "qwen" else None
    router._model_for = lambda *a, **k: "qwen-model"
    router._stream_provider = stream_ok
    out = "".join(router.stream("sys", [{"role": "user", "content": "hi"}],
                                provider_override="qwen"))
    assert out == "stream-ok" and seen_stream == ["qwen"]
    seen_stream.clear()
    router2._get_client = lambda p: object() if p != "qwen" else None
    router2._model_for = lambda *a, **k: "deepseek-chat"
    router2._stream_provider = stream_ok
    out2 = "".join(router2.stream("sys", [{"role": "user", "content": "hi"}],
                                  provider_override="qwen"))
    assert seen_stream == [] and "失败" in out2
    assert router2.provider == "deepseek"


def test_backend_passes_model_override_only_when_caller_accepts():
    seen = {}

    def caller(system, messages, images=None, model=None):
        seen["model"] = model
        return '[{"action":"click","x":1,"y":2}]'

    b = build_backend("deepseek-cua", caller, allow_cloud=True)
    assert b.decide(_png(), "打开设置")
    assert seen["model"] == "deepseek-chat"

    plain = Caller('[{"action":"click","x":1,"y":2}]')
    b2 = build_backend("deepseek-cua", plain, allow_cloud=True)
    assert b2.decide(_png(), "打开设置")
    assert len(plain.calls) == 1 and len(plain.calls[0]) == 3

    local_seen = {}

    def local_caller(system, messages, images=None, model=None):
        local_seen["model"] = model
        return '[{"action":"click","x":1,"y":2}]'

    b3 = build_backend("local", local_caller, allow_cloud=False)
    assert b3.decide(_png(), "打开设置")
    assert local_seen["model"] is None


class Auditor:
    def __init__(self):
        self.records = []

    def record(self, **kw):
        self.records.append(kw)
        return "did-1"


def test_backend_engine_route_high_risk_to_strongest_with_audit():
    reg = BackendRegistry()
    reg.register(build_backend("local", Caller('[{"action":"scroll","dy":1}]'), allow_cloud=False))
    reg.register(build_backend("claude-cua", Caller('[{"action":"click","x":1}]'), allow_cloud=True))
    aud = Auditor()
    eng = BackendEngine(reg, auditor=aud, strongest_name="claude-cua")
    p = eng.propose(_png(), "请帮我付款并下单")
    assert p.approved is True and p.source == "claude-cua" and p.force_hitl is True
    assert "force_hitl=True" in p.reason
    assert any(r.get("action") == "cua_api_call" for r in aud.records)


def test_backend_engine_low_risk_prefers_local():
    reg = BackendRegistry()
    reg.register(build_backend("local", Caller('[{"action":"scroll","dy":1}]'), allow_cloud=False))
    reg.register(build_backend("claude-cua", Caller('[{"action":"click","x":1}]'), allow_cloud=True))
    eng = BackendEngine(reg, strongest_name="claude-cua")
    p = eng.propose(_png(), "滚动查找价格")
    assert p.source == "local" and p.actions[0][0] == "mouse:scroll"


def test_backend_engine_no_action_is_not_approved():
    reg = BackendRegistry()
    reg.register(build_backend("local", Caller("not json"), allow_cloud=False))
    eng = BackendEngine(reg)
    p = eng.propose(_png(), "打开设置")
    assert p.approved is False


def test_foxclaw_cua_provider_override_uses_qwen_caller(tmp_path, monkeypatch):
    monkeypatch.setenv("FOXCLAW_SKIP_DOTENV", "1")
    monkeypatch.setenv("FOXCLAW_EMBEDDING_MODEL", "foxclaw-nonexistent-fast")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HKC_EMBEDDING", "stub")
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-qwen-test")
    monkeypatch.setenv("FOXCLAW_CUA_BACKEND", "1")
    monkeypatch.setenv("FOXCLAW_CUA_ALLOW_CLOUD", "1")
    monkeypatch.setenv("FOXCLAW_CUA_PROVIDER", "qwen")
    monkeypatch.setenv("FOXCLAW_CUA_BACKEND_MODEL", "qwen3.7-plus")
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_ADVISORY", raising=False)
    monkeypatch.delenv("FOXCLAW_CUA_LIVE_ENABLED", raising=False)
    import asyncio
    from foxclaw import Foxclaw

    os_inst = Foxclaw(data_dir=tmp_path)
    try:
        assert os_inst.router.provider == "deepseek"
        assert os_inst.cua_registry.names() == ["qwen-cua"]
        assert os_inst.cua_engine._strongest == "qwen-cua"
        called = {}

        def fake_complete(system, messages, images=None, model=None,
                          provider_override=None):
            called.update({"model": model, "provider_override": provider_override})
            return '[{"action":"click","x":1,"y":2}]'

        os_inst.router.complete = fake_complete
        backend = os_inst.cua_registry.get("qwen-cua")
        actions = backend.decide(_png(), "打开设置")
        assert [a.type for a in actions] == ["mouse:click"]
        assert called == {"model": "qwen3.7-plus", "provider_override": "qwen"}
    finally:
        asyncio.run(os_inst.aclose())


def _cua_env(monkeypatch):
    monkeypatch.setenv("FOXCLAW_SKIP_DOTENV", "1")
    monkeypatch.setenv("FOXCLAW_EMBEDDING_MODEL", "foxclaw-nonexistent-fast")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HKC_EMBEDDING", "stub")
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("FOXCLAW_CUA_BACKEND", "1")
    monkeypatch.setenv("FOXCLAW_CUA_ALLOW_CLOUD", "1")
    monkeypatch.delenv("FOXCLAW_EDGE_CLOUD_ADVISORY", raising=False)
    monkeypatch.delenv("FOXCLAW_CUA_LIVE_ENABLED", raising=False)


def test_foxclaw_cua_forced_provider_missing_credentials_blocks_cloud(tmp_path, monkeypatch):
    _cua_env(monkeypatch)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("FOXCLAW_CUA_PROVIDER", "qwen")
    monkeypatch.setenv("FOXCLAW_CUA_BACKEND_MODEL", "kimi-k3.1-pro")
    import asyncio
    from foxclaw import Foxclaw

    os_inst = Foxclaw(data_dir=tmp_path)
    try:
        assert os_inst.router.provider == "deepseek"
        assert os_inst.cua_registry.names() == []
        assert os_inst.cua_engine._strongest == "local"
        assert os_inst.cua_engine._default == "local"
    finally:
        asyncio.run(os_inst.aclose())


def test_foxclaw_cua_same_provider_caller_stays_locked(tmp_path, monkeypatch):
    _cua_env(monkeypatch)
    monkeypatch.setenv("FOXCLAW_CUA_PROVIDER", "deepseek")
    monkeypatch.delenv("FOXCLAW_CUA_BACKEND_MODEL", raising=False)
    import asyncio
    from foxclaw import Foxclaw

    os_inst = Foxclaw(data_dir=tmp_path)
    try:
        assert os_inst.cua_registry.names() == ["deepseek-cua"]
        called = {}

        def fake_complete(system, messages, images=None, model=None,
                          provider_override=None):
            called.update({"model": model, "provider_override": provider_override})
            return '[{"action":"click","x":1,"y":2}]'

        os_inst.router.complete = fake_complete
        actions = os_inst.cua_registry.get("deepseek-cua").decide(_png(), "打开设置")
        assert [a.type for a in actions] == ["mouse:click"]
        assert called == {"model": "deepseek-chat", "provider_override": "deepseek"}
    finally:
        asyncio.run(os_inst.aclose())
