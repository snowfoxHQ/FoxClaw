"""FSRS-6 可选调度:默认 SM-2 不变,单卡 opt-in 与持久化契约兼容。"""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta

from foxclaw.learning import Fsrs6Scheduler, ReviewState, SpacedRepetition
from foxclaw.learning.fsrs6 import DEFAULT_PARAMETERS, GRADE_TO_RATING


NOW = datetime(2026, 6, 1, 9, 0, 0)


def test_default_is_sm2_without_fsrs_signals():
    sr = SpacedRepetition()
    state = ReviewState(item_id="a", due_date=(NOW - timedelta(days=1)).isoformat())
    sr.review(state, 4)

    assert state.interval == 1
    assert state.ease_factor == 2.5
    assert state.signals == {}
    assert "algorithm" not in asdict(state)["signals"]


def test_fsrs6_formulas_match_reference():
    fsrs = Fsrs6Scheduler()
    assert len(DEFAULT_PARAMETERS) == 21
    assert fsrs.parameters == DEFAULT_PARAMETERS

    for rating in range(1, 5):
        assert fsrs.initial_stability(rating) == DEFAULT_PARAMETERS[rating - 1]
        assert 1.0 <= fsrs.initial_difficulty(rating) <= 10.0
    assert fsrs.initial_difficulty(1) == DEFAULT_PARAMETERS[4]

    # t=S 时预测保持率约等于 desired_retention;desired_retention=0.9 时下一间隔≈S
    assert abs(fsrs.retrievability(10.0, 10.0) - 0.9) < 1e-9
    assert fsrs.next_interval_days(10.0) == 10

    recall = [fsrs.next_stability(5.0, 10.0, 0.8, r) for r in (2, 3, 4)]
    assert recall[0] < recall[1] < recall[2]
    assert all(s > 10.0 for s in recall)
    forget = fsrs.next_stability(5.0, 10.0, 0.8, 1)
    assert forget < 10.0
    assert fsrs.short_term_stability(10.0, 4) > 10.0


def test_per_card_opt_in_and_grade_mapping():
    sr = SpacedRepetition()
    state = ReviewState(item_id="a", due_date=(NOW - timedelta(days=1)).isoformat(),
                        signals={"algorithm": "fsrs6"})
    sr.review(state, 5)
    # 5 分 = Easy(4) -> 首次复习毕业进入 Review,间隔取初始稳定性
    assert state.signals["algorithm"] == "fsrs6"
    assert state.signals["fsrs_state"] == "review"
    assert state.signals["fsrs_stability"] == DEFAULT_PARAMETERS[3]
    assert state.signals["fsrs_difficulty"] == round(
        Fsrs6Scheduler().initial_difficulty(GRADE_TO_RATING[5]), 4)
    assert state.interval >= 1
    assert 0.0 <= state.mastery <= 1.0

    # 切回 SM-2 仅影响后续复习,FSRS 状态保留
    sr.review(state, 4, algorithm="sm2")
    assert state.signals["fsrs_stability"] == DEFAULT_PARAMETERS[3]
    assert state.ease_factor == 2.5


def test_same_day_review_uses_short_term_stability():
    sr = SpacedRepetition(algorithm="fsrs6")
    state = ReviewState(item_id="a")
    sr.fsrs.review(state, 5, now=NOW)
    first_stability = state.signals["fsrs_stability"]
    expected = sr.fsrs.short_term_stability(first_stability, 4)

    sr.fsrs.review(state, 5, now=NOW + timedelta(minutes=20))
    assert expected > first_stability
    assert state.signals["fsrs_stability"] == round(expected, 4)


def test_lapse_in_review_increments_lapses_and_resets_repetitions():
    sr = SpacedRepetition(algorithm="fsrs6")
    state = ReviewState(item_id="a")
    sr.fsrs.review(state, 5, now=NOW)
    sr.fsrs.review(state, 5, now=NOW + timedelta(days=10))
    assert state.repetitions == 2 and state.lapses == 0

    sr.fsrs.review(state, 0, now=NOW + timedelta(days=20))
    assert state.repetitions == 0 and state.lapses == 1
    assert state.signals["fsrs_state"] == "relearning"
    assert state.signals["fsrs_stability"] < DEFAULT_PARAMETERS[3]

    # 重学阶段再次遗忘不再重复累加 lapses
    sr.fsrs.review(state, 0, now=NOW + timedelta(days=20, minutes=15))
    assert state.lapses == 1 and state.signals["fsrs_state"] == "relearning"


def test_fsrs_state_survives_dict_roundtrip_and_downstream_stats():
    sr = SpacedRepetition()
    state = ReviewState(item_id="a", signals={"algorithm": "fsrs6"})
    sr.review(state, 4)
    restored = ReviewState(**asdict(state))
    assert restored.mastery == state.mastery
    assert restored.signals == state.signals

    restored.due_date = (datetime.now() - timedelta(days=1)).isoformat()
    assert SpacedRepetition.due_items([restored]) == [restored]
    assert isinstance(SpacedRepetition.learning_load([restored]), dict)
    assert isinstance(SpacedRepetition.forgetting_risk([restored], 3), list)


def test_review_grade_api_opt_in(monkeypatch):
    import foxclaw.api.routes.review as route

    class FakeKu:
        ku_id = "ki_fsrs"
        name = "测试卡"
        status = "active"
        extra = {}

    ku = FakeKu()

    class FakeStore:
        def get(self, ku_id):
            return ku if ku_id == ku.ku_id else None

        def update_extra(self, ku_id, fn):
            ku.extra = fn(dict(ku.extra or {}))
            return ku.extra

    monkeypatch.setattr(route, "_store", lambda: FakeStore())
    out = asyncio.run(route.review_grade(
        route.GradeIn(ku_id=ku.ku_id, grade=4, signals={"algorithm": "fsrs6"})
    ))
    assert out["ok"] is True
    assert out["review"]["signals"]["algorithm"] == "fsrs6"
    assert out["review"]["signals"]["fsrs_stability"] > 0
