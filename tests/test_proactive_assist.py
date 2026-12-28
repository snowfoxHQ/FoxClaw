"""主动协助：观察四元组、反馈闭环、证据二部图与可读偏好规则。"""

import asyncio
from datetime import datetime, timedelta

import pytest

from foxclaw.core import proactive_assist as assist
from foxclaw.core.proactive_assist import (
    MAX_RULE_CHANGES, MAX_RULES, MIN_AMBIGUOUS_CLOSES, SUGGEST_TTL_MINUTES,
    SUPPRESS_MINUTES, Observer, ObservationSignal, AssistStore,
    build_model_judge, build_model_reflector,
)


class _Clock:
    def __init__(self, start=datetime(2026, 12, 28, 10, 0)):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, minutes=0):
        self.now += timedelta(minutes=minutes)


def test_observer_local_heuristic_and_fail_closed():
    obs = Observer()
    quiet = obs.evaluate("正在检查文档全文，看到 TODO")
    assert quiet.need_support is False
    assert quiet.rationale == "no_help_cue"
    assert quiet.source == "local"

    help_cue = obs.evaluate({"observation": "又在填同一个表单", "user_intent": "反复失败，我卡住了"})
    assert help_cue.need_support is True
    assert help_cue.rationale == "explicit_help_cue"
    assert help_cue.confidence == 0.6

    explicit = obs.evaluate({"observation": "x", "need_support": False})
    assert explicit.need_support is False

    def bad_judge(_payload):
        raise RuntimeError("vlm down")

    failed = Observer(judge=bad_judge).evaluate("帮我看看")
    assert failed.need_support is False
    assert failed.source == "judge_fail_closed"
    assert failed.confidence == 0.0

    def invalid_judge(_payload):
        return {"need_support": "maybe"}

    assert Observer(judge=invalid_judge).evaluate("x").need_support is False

    seen = {}

    def good_judge(payload):
        seen.update(payload)
        return {"observation": "编辑器里报错", "user_intent": "修 bug",
                "rationale": "明显卡住", "need_support": "yes", "confidence": 0.8}

    ok = Observer(judge=good_judge).evaluate("x", rules=["报错且卡住时帮助"])
    assert ok.need_support is True and ok.source == "judge" and ok.confidence == 0.8
    assert seen["rules"] == ["报错且卡住时帮助"]


def test_observation_bipartite_evidence_and_provenance(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    a = store.record_observation(ObservationSignal("光标停在 TODO", "填表", "no_help_cue", False, 0.35))
    b = store.record_observation(ObservationSignal("同一操作第三次", "反复重试", "help_cue", True, 0.6))

    assert store.propose("用户卡住时愿意被提醒", [])["code"] == "no_valid_evidence"
    assert store.propose("用户卡住时愿意被提醒", ["missing"])["code"] == "no_valid_evidence"

    p1 = store.propose("反复失败时希望被提醒", [b["id"]])["proposition"]
    again = store.propose("反复失败时希望被提醒", [a["id"]])["proposition"]
    assert again["id"] == p1["id"] and set(again["evidence"]) == {a["id"], b["id"]}

    ev = store.proposition_evidence(p1["id"])
    assert {e["id"] for e in ev} == {a["id"], b["id"]}

    edited = store.edit_proposition(p1["id"], "反复失败时先提醒再动手", reason="用户更正")
    assert edited["ok"] and edited["proposition"]["amendments"][0]["before"] == "反复失败时希望被提醒"

    assert store.delete_proposition(p1["id"], reason="不再适用")["ok"]
    assert store.list_propositions() == []
    assert store.proposition_evidence(p1["id"]) == []

    restarted = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    assert len(restarted.recent_observations(10)) == 2
    assert restarted.list_propositions("all")[0]["status"] == "deleted"


def test_suggestion_feedback_loop(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)

    quiet = store.observe_and_maybe_suggest("正在浏览日志")
    assert quiet["signal"]["need_support"] is False and quiet["suggestion"] is None
    assert store.pending_suggestions() == []

    hit = store.observe_and_maybe_suggest("表单反复失败，我卡住了，帮我看看", detail="先检查校验规则")
    sug = hit["suggestion"]
    assert sug["state"] == "proposed"
    assert sug["invite"] and sug["detail"] == "先检查校验规则"

    dup = store.observe_and_maybe_suggest("表单反复失败，我卡住了，帮我看看", detail="先检查校验规则")
    assert dup["suggestion"] is None

    assert store.feedback(sug["id"], "nope")["code"] == "unknown_action"
    assert store.feedback("sug_missing", "accept")["code"] == "unknown_suggestion"

    acc = store.feedback(sug["id"], "accept")
    assert acc["ok"] and acc["suggestion"]["state"] == "accepted"
    assert acc["sample"]["predicted"] is True and acc["sample"]["expected"] is True
    assert store.feedback(sug["id"], "dismiss")["code"] == "already_settled"

    hit2 = store.observe_and_maybe_suggest("搜索反复失败，教我怎么做", detail="改用精确匹配")
    closed = store.feedback(hit2["suggestion"]["id"], "closed")
    assert closed["suggestion"]["state"] == "closed"
    assert closed["suggestion"]["feedback"] is None and closed["suggestion"]["ambiguous"] is True
    assert closed["sample"] is None and store.wrong_samples() == []

    stats = store.feedback_stats()
    assert (stats["accepted"], stats["rejected"], stats["ambiguous"], stats["proposed"]) == (1, 0, 1, 0)


def test_missed_opportunity_needs_repeated_evidence(tmp_path):
    store = AssistStore(clock=_Clock())
    store.observe_and_maybe_suggest("编辑季度报表")
    first = store.record_missed_opportunity("编辑季度报表")
    assert first["ok"] and first["sample"] is None and first["count"] == 1
    second = store.record_missed_opportunity("编辑季度报表", reason="user_asked")
    assert second["sample"] is not None
    assert second["sample"]["predicted"] is False and second["sample"]["expected"] is True
    assert second["sample"]["source"] == "missed"
    assert store.record_missed_opportunity("")["code"] == "empty_observation"


def test_close_is_ambiguous_and_suppression_decays(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    sample = None
    for i in range(MIN_AMBIGUOUS_CLOSES):
        res = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail=f"要不要自动排版 {i}")
        fb = store.feedback(res["suggestion"]["id"], "closed")
        assert fb["suggestion"]["ambiguous"] is True
        if i < MIN_AMBIGUOUS_CLOSES - 1:
            assert fb["sample"] is None and store.wrong_samples() == []
        else:
            sample = fb["sample"]
            assert sample["source"] == "repeated_close" and sample["weak"] is True
            assert sample["expected"] is False
            assert [s["id"] for s in store.wrong_samples()] == [sample["id"]]

    muted = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail="要不要自动排版 3")
    assert muted["suggestion"] is None and muted["suppressed"] is True
    assert store.feedback_stats()["suppressed"] == 1

    clock.advance(minutes=SUPPRESS_MINUTES + 1)
    resumed = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail="换个建议")
    assert resumed["suggestion"] is not None and resumed["suppressed"] is False
    assert store.feedback(resumed["suggestion"]["id"], "accept")["ok"]
    assert store.feedback_stats()["suppressed"] == 0


def test_unopened_suggestions_expire_as_ambiguous(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    store.observe_and_maybe_suggest("卡住，帮我", detail="看这条报错")
    assert store.expire_unopened() == 0

    clock.advance(minutes=SUGGEST_TTL_MINUTES + 1)
    assert store.expire_unopened() == 1
    assert store.pending_suggestions() == []
    sug = store.list_suggestions()[0]
    assert sug["state"] == "closed" and sug["feedback"] is None
    assert sug["source"] == "ttl_unopened" and store.wrong_samples() == []
    assert store.feedback_stats()["ambiguous"] == 1


def test_rule_evidence_and_reflection_link(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    obs = store.record_observation(
        ObservationSignal("表单报错", "修表单", "explicit_help_cue", True, 0.6))
    rule = store.add_rule("卡住时先给步骤",
                          evidence=[obs["id"], "obs_missing"])["rule"]
    assert rule["evidence"] == [obs["id"]]
    assert store.rule_evidence(rule["id"])[0]["id"] == obs["id"]
    assert store.rule_evidence("rule_missing") == []

    hit = store.observe_and_maybe_suggest("表单报错，帮我看看", detail="先校验字段")
    store.feedback(hit["suggestion"]["id"], "dismiss")
    out = store.apply_reflection(lambda _s, _r: [
        {"op": "add", "text": "明确求助再开口"}])
    assert out["changed"] == 1
    learned = [r for r in store.list_rules() if r["text"] == "明确求助再开口"][0]
    assert store.rule_evidence(learned["id"])[0]["id"] == hit["observation"]["id"]


def test_preference_rules_cap_and_reflection(tmp_path):
    clock = _Clock()
    store = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    assert store.add_rule("  ")["code"] == "empty_rule"
    r = store.add_rule("正在创作时不要打断", evidence=["obs_x"])["rule"]
    assert store.add_rule("正在创作时不要打断")["code"] == "duplicate_rule"
    assert store.edit_rule(r["id"], "正在创作正文时保持安静")["rule"]["text"] == "正在创作正文时保持安静"
    assert store.remove_rule("rule_missing")["code"] == "unknown_rule"

    for i in range(MAX_RULES - 1):
        assert store.add_rule(f"规则 {i}")["ok"]
    assert store.add_rule("超上限")["code"] == "rules_full"
    assert len(store.list_rules()) == MAX_RULES
    assert store.reset_rules() == {"ok": True, "removed": MAX_RULES}
    assert store.list_rules() == []

    # 反馈产生错误样本 → 反思生成规则改动，上限 8 处
    for i in range(3):
        res = store.observe_and_maybe_suggest(f"第{i}次卡住，帮我", detail=f"建议{i}")
        store.feedback(res["suggestion"]["id"], "dismiss")
    assert len(store.wrong_samples()) == 3
    assert store.apply_reflection()["reason"] == "no_reflector"

    proposals = [{"op": "add", "text": f"批量规则 {i}"} for i in range(MAX_RULE_CHANGES + 2)]
    applied = store.revise_rules(proposals)
    assert applied["changed"] == MAX_RULE_CHANGES

    def reflector(samples, rules):
        assert len(samples) == 3 and len(rules) >= 1
        return [{"op": "edit", "rule_id": store.list_rules()[0]["id"],
                 "text": "用户明确说卡住时再提醒"}]

    out = store.apply_reflection(reflector)
    assert out["changed"] == 1 and out["samples"] == 3
    assert store.list_rules()[0]["text"] == "用户明确说卡住时再提醒"
    assert store.wrong_samples() == []
    assert store.apply_reflection(reflector)["reason"] == "no_samples"

    restarted = AssistStore(persist_path=tmp_path / "assist.json", clock=clock)
    assert len(restarted.list_rules()) >= 1


def test_assist_api_routes():
    from fastapi import HTTPException
    from foxclaw.api.routes import assist as route

    store = AssistStore(clock=_Clock())
    assist.set_active(store)
    try:
        out = asyncio.run(route.assist_observe(route.ObserveIn(
            observation="卡住了，帮我", detail="看这条报错")))
        sid = out["suggestion"]["id"]
        st = asyncio.run(route.assist_status())
        assert st["status"]["observations"] == 1
        assert st["status"]["pending_suggestions"] == 1

        fb = asyncio.run(route.assist_feedback(sid, route.FeedbackIn(action="dismiss")))
        assert fb["suggestion"]["state"] == "dismissed"

        rule = asyncio.run(route.assist_add_rule(route.RuleIn(
            text="卡住时先问", evidence=[out["observation"]["id"], "obs_missing"])))["rule"]
        assert rule["evidence"] == [out["observation"]["id"]]
        assert asyncio.run(route.assist_rule_evidence(rule["id"]))["evidence"][0]["id"] == out["observation"]["id"]
        assert asyncio.run(route.assist_expire())["expired"] == 0
        assert asyncio.run(route.assist_edit_rule(rule["id"], route.EditIn(text="卡住时先问再动")))["ok"]
        assert asyncio.run(route.assist_remove_rule(rule["id"]))["ok"]

        obs_id = out["observation"]["id"]
        prop = asyncio.run(route.assist_propose(route.PropositionIn(
            claim="反复失败时需要帮助", evidence=[obs_id])))["proposition"]
        assert asyncio.run(route.assist_evidence(prop["id"]))["evidence"][0]["id"] == obs_id
        assert asyncio.run(route.assist_edit_prop(
            prop["id"], route.EditIn(claim="反复失败时需要提醒")))["ok"]
        assert asyncio.run(route.assist_delete_prop(prop["id"]))["ok"]

        assert asyncio.run(route.assist_reflect(route.ReflectIn()))["reason"] == "no_proposals"
        assert asyncio.run(route.assist_reflect(route.ReflectIn(
            proposals=[{"op": "add", "text": "新规则"}])))["changed"] == 1
        assert asyncio.run(route.assist_reset(route.ResetIn(what="rules")))["ok"]
    finally:
        assist.set_active(None)

    with pytest.raises(HTTPException):
        asyncio.run(route.assist_status())


class _FakeRouter:
    is_stub = False

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, system, messages, max_tokens=2048, agent_id="", **kw):
        self.calls.append((system, messages, agent_id))
        return self.replies.pop(0)


def test_model_judge_and_reflector_wiring():
    assert build_model_judge(None) is None
    assert build_model_judge(type("R", (), {"is_stub": True})()) is None

    router = _FakeRouter([
        '```json\n{"observation":"重复报错","user_intent":"修复",'
        '"rationale":"明显受阻","need_support":true,"confidence":0.82}\n```',
        "not json",
    ])
    judge = build_model_judge(router)
    assert judge is not None
    sig = Observer(judge=judge).evaluate("页面反复报错")
    assert sig.need_support is True and sig.source == "judge"
    assert sig.confidence == pytest.approx(0.82)
    assert router.calls[0][2] == "assist"
    failed = Observer(judge=judge).evaluate("普通操作")
    assert failed.need_support is False and failed.source == "judge_fail_closed"

    clock = _Clock()
    reflector_router = _FakeRouter([
        '{"proposals":[{"op":"add","text":"卡住时先给步骤"}]}',
        "[]",
    ])
    store = AssistStore(clock=clock, reflector=build_model_reflector(reflector_router))
    res = store.observe_and_maybe_suggest("卡住，帮我", detail="建议")
    store.feedback(res["suggestion"]["id"], "dismiss")
    out = store.apply_reflection()
    assert out["ok"] is True and out["changed"] == 1
    assert store.list_rules()[0]["text"] == "卡住时先给步骤"
    assert store.wrong_samples() == []
    assert store.status()["model_reflector"] is True


def test_assist_status_expires_stale_suggestions():
    from foxclaw.api.routes import assist as route

    clock = _Clock()
    store = AssistStore(clock=clock)
    assist.set_active(store)
    try:
        asyncio.run(route.assist_observe(route.ObserveIn(
            observation="卡住了，帮我", detail="看这条报错")))
        clock.advance(minutes=SUGGEST_TTL_MINUTES + 1)
        st = asyncio.run(route.assist_status())
        assert st["status"]["pending_suggestions"] == 0
        assert st["status"]["feedback"]["ambiguous"] == 1
        assert st["suggestions"][0]["state"] == "closed"
    finally:
        assist.set_active(None)


def test_assist_timing_eval():
    from evals.assist.run_evals import evaluate

    report = evaluate()
    assert report["passed"] is True
    assert report["recall"] >= 0.8 and report["fpr"] <= 0.15
    assert report["feedback_decay_ok"] is True


def test_reflect_route_uses_model_reflector():
    from foxclaw.api.routes import assist as route

    router = _FakeRouter([
        '[{"op":"add","text":"卡住时先问"}]',
    ])
    store = AssistStore(clock=_Clock(),
                        reflector=build_model_reflector(router))
    assist.set_active(store)
    try:
        obs = store.observe_and_maybe_suggest("卡住，帮我", detail="x")
        store.feedback(obs["suggestion"]["id"], "dismiss")
        out = asyncio.run(route.assist_reflect(route.ReflectIn()))
        assert out["ok"] is True and out["changed"] == 1
        assert len(router.calls) == 1
    finally:
        assist.set_active(None)
