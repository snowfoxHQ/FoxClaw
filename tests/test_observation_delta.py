"""阶段2：UIA/OCR 增量返回与稳定引用（保留观察授权与执行前重查）。"""
import json

import pytest

from foxclaw.core.injection_guard import TAINT_SENSITIVE
from foxclaw.desktop.state_delta import (ObservationDeltaCache,
                                         compact_delta_text, stable_ref)
from foxclaw.kernel.policy_gate import PolicyGate
from foxclaw.skills.observation import (ObservationRules, evaluate_observation,
                                        observe)

pytestmark = pytest.mark.anyio


def _uia(*elements):
    return {"ok": True, "root": "root", "count": len(elements),
            "elements": [dict({"index": i, "name": "", "type": "Button",
                               "automation_id": "", "class": "", "rect": [0, 0, 10, 10],
                               "value": ""}, **e) for i, e in enumerate(elements)]}


def _ocr(*lines):
    return {"ok": True, "text": "\n".join(l for l in lines), "language": "zh-CN",
            "count": len(lines),
            "lines": [{"text": t, "words": [{"text": t, "rect": [0, i * 20, 80, 18]}]}
                      for i, t in enumerate(lines)]}


def test_uia_baseline_then_delta_with_stable_refs():
    cache = ObservationDeltaCache()
    first = cache.update("uia", _uia(
        {"name": "确定", "automation_id": "btn.ok"},
        {"name": "取消", "automation_id": "btn.cancel"}))
    assert first["mode"] == "baseline" and first["total"] == 2
    assert len(first["items"]) == 2 and first["unchanged"] == 0
    assert len(first["refs"]) == 2
    ok_ref = next(r for r, item in first["refs"].items() if item == 0)
    assert ok_ref == stable_ref("uia", {"automation_id": "btn.ok"})
    assert first["authorization_effect"] == "none"
    assert first["terminal_effect"] == "none"

    # 完全相同 → 不返回任何控件，只回未变计数
    same = cache.update("uia", _uia(
        {"name": "确定", "automation_id": "btn.ok"},
        {"name": "取消", "automation_id": "btn.cancel"}))
    assert same["mode"] == "delta" and same["items"] == [] and same["unchanged"] == 2
    assert same["baseline_frame_id"] == first["baseline_frame_id"]

    # 改名 + 新增 + 移除，且索引整体后移 → 稳定引用不变
    changed = cache.update("uia", _uia(
        {"name": "占位", "automation_id": "btn.placeholder"},
        {"name": "确认", "automation_id": "btn.ok"},
        {"name": "帮助", "automation_id": "btn.help"}))
    statuses = {i["status"] for i in changed["items"]}
    assert statuses == {"changed", "added", "removed"}
    assert len(changed["items"]) == 4 and changed["unchanged"] == 0
    assert ok_ref in changed["refs"] and changed["refs"][ok_ref] == 1
    text = compact_delta_text(changed)
    assert "stable_refs=" in text and "delta:" in text
    assert len(text) < 2600


def test_ocr_delta_only_returns_changed_lines():
    cache = ObservationDeltaCache()
    base = cache.update("ocr", _ocr("余额 100", "预算 500"))
    assert base["mode"] == "baseline" and base["total"] == 2
    nxt = cache.update("ocr", _ocr("余额 120", "预算 500", "已保存"))
    assert nxt["mode"] == "delta" and nxt["unchanged"] == 1
    assert [i["status"] for i in nxt["items"]] == ["added", "added", "removed"]
    assert {i["text"] for i in nxt["items"]} == {"已保存", "余额 120", "余额 100"}
    dup = cache.update("ocr", _ocr("相同", "相同"))
    assert len(dup["refs"]) == 2 and len(set(dup["refs"])) == 2


async def test_observe_delta_enforces_authorization_and_wraps_untrusted():
    cache = ObservationDeltaCache()
    gate = PolicyGate(observation_evaluator=evaluate_observation)
    calls = []

    async def perceive(**kw):
        calls.append(kw)
        return _uia({"name": "确定", "automation_id": "btn.ok"})

    denied = await observe(gate, perceive, "uia", "full",
                           rules=ObservationRules(allow=["screen:*"]),
                           delta_cache=cache, delta=True)
    assert denied.allowed is False and calls == []
    assert denied.wrapped == ""

    ok = await observe(gate, perceive, "uia", "full",
                       rules=ObservationRules(allow=["uia:*"]),
                       delta_cache=cache, delta=True)
    assert ok.allowed is True and ok.taint == TAINT_SENSITIVE
    assert '<untrusted source="uia"' in ok.wrapped
    assert '"mode": "baseline"' in ok.wrapped and '"refs"' in ok.wrapped
    assert isinstance(ok.raw, dict) and "elements" in ok.raw
    assert cache.snapshot("uia")["count"] == 1


async def test_observe_delta_fails_safe_to_full_payload_on_cache_error():
    class _Broken:
        def update(self, *a, **kw):
            raise RuntimeError("boom")

    async def perceive(**kw):
        return _uia({"name": "确定", "automation_id": "btn.ok"})

    gate = PolicyGate(observation_evaluator=evaluate_observation)
    ok = await observe(gate, perceive, "uia", "full",
                       rules=ObservationRules(allow=["uia:*"]),
                       delta_cache=_Broken(), delta=True)
    assert ok.allowed is True and "elements" in ok.wrapped
    assert '<untrusted source="uia"' in ok.wrapped


async def test_api_uitree_ocr_delta_query(monkeypatch):
    import foxclaw.api as _api
    from foxclaw.api.routes.desktop import desktop_ocr, desktop_uitree
    from foxclaw.skills.observation import ObservationResult

    seen = {}

    async def fake_ui_tree(*args, **kw):
        seen["ui"] = kw
        return ObservationResult(True, "uia", kw.get("scope", "full"),
                                 wrapped="<untrusted source=uia>delta</untrusted>",
                                 raw=_uia(), taint=TAINT_SENSITIVE, decision_id="d1")

    async def fake_ocr(*args, **kw):
        seen["ocr"] = kw
        return ObservationResult(True, "ocr", "full",
                                 wrapped="<untrusted source=ocr>delta</untrusted>",
                                 raw=_ocr(), taint=TAINT_SENSITIVE, decision_id="d2")

    monkeypatch.setattr(_api, "os_instance", lambda: type(
        "OS", (), {"ui_tree": fake_ui_tree, "ocr": fake_ocr})())
    r = await desktop_uitree(delta=True, target="Notepad")
    assert r["ok"] is True and "delta" in r["wrapped"] and "raw" not in r
    assert seen["ui"]["delta"] is True and seen["ui"]["delta_target"] == "Notepad"
    assert seen["ui"]["scope"] == "window:Notepad"
    assert seen["ui"]["perceive_kwargs"] == {"target": "Notepad"}
    r2 = await desktop_ocr(delta=True)
    assert r2["ok"] is True and seen["ocr"]["delta"] is True


def test_tool_invoke_passes_delta_and_target(monkeypatch):
    from foxclaw.agents.mixins.tool_exec import _invoke_observe_tool
    seen = {}

    async def fake_cap(**kw):
        seen.update(kw)
        return type("R", (), {"allowed": True, "wrapped": "delta", "taint": 2})()

    agent = type("A", (), {"_caps": {"ui_tree": fake_cap}})()
    out = _invoke_observe_tool(agent, "ui_tree", {"delta": True, "target": "记事本"},
                               lambda t: None)
    assert out == "delta" and seen["delta"] is True and seen["delta_target"] == "记事本"
    assert seen["scope"] == "window:记事本" and seen["perceive_kwargs"] == {"target": "记事本"}


def test_delta_cache_bounds_and_invalidate():
    cache = ObservationDeltaCache(max_keys=2)
    cache.update("uia", _uia({"name": "A"}), target="w1")
    cache.update("uia", _uia({"name": "B"}), target="w2")
    cache.update("uia", _uia({"name": "C"}), target="w3")
    assert cache.snapshot("uia", "w1")["cached"] is False
    cache.invalidate("uia", "w2")
    assert cache.snapshot("uia", "w2")["cached"] is False
    assert cache.snapshot("uia", "w3")["cached"] is True
    cache.reset()
    assert cache.snapshot("uia", "w3")["cached"] is False
    assert cache.update("unknown", {"ok": True}) is None
    assert cache.update("uia", {"ok": False}) is None
    assert json.loads(json.dumps(cache.update("uia", _uia({"name": "X"}))))["mode"] == "baseline"
