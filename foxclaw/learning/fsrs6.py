"""FSRS-6 可选调度器（Free Spaced Repetition Scheduler）。

默认复习仍走 SM-2；仅当 ``ReviewState.signals["algorithm"] == "fsrs6"``
或显式构造 ``SpacedRepetition(algorithm="fsrs6")`` 时启用。

公式与 21 个默认权重对齐 open-spaced-repetition/py-fsrs 的 FSRS-6 实现；
不启用 fuzz，保证同一状态与评分可复现。FSRS 状态写入 ``ReviewState.signals``，
不改动 ``KU.extra["review"]`` 的持久化契约。
"""

import math
from datetime import datetime, timedelta

from .models import ReviewState

DEFAULT_PARAMETERS = (
    0.212, 1.2931, 2.3065, 8.2956, 6.4133, 0.8334, 3.0194,
    0.001, 1.8722, 0.1666, 0.796, 1.4835, 0.0614, 0.2629,
    1.6483, 0.6014, 1.8729, 0.5425, 0.0912, 0.0658, 0.1542,
)

STABILITY_MIN = 0.001
MIN_DIFFICULTY = 1.0
MAX_DIFFICULTY = 10.0
MAX_INTERVAL_DAYS = 36500
LEARNING_STEPS_MIN = (1, 10)
RELEARNING_STEPS_MIN = (10,)

# SM-2 的 0~5 分映射到 FSRS 的 Again(1)/Hard(2)/Good(3)/Easy(4)
GRADE_TO_RATING = {0: 1, 1: 1, 2: 1, 3: 2, 4: 3, 5: 4}


def _as_float(value) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


class Fsrs6Scheduler:
    """FSRS-6 记忆稳定性/难度调度，输出仍兼容 ReviewState 的 interval/due_date。"""

    def __init__(self, parameters=DEFAULT_PARAMETERS, desired_retention: float = 0.9):
        self.parameters = tuple(parameters)
        if len(self.parameters) != 21:
            raise ValueError("FSRS-6 需要 21 个权重")
        if not 0 < desired_retention < 1:
            raise ValueError("desired_retention 必须在 (0, 1) 之间")
        self.desired_retention = desired_retention
        self.decay = -self.parameters[20]
        self.factor = 0.9 ** (1 / self.decay) - 1

    def retrievability(self, stability: float, elapsed_days: float) -> float:
        """遗忘曲线 R(t,S) = (1 + factor * t / S) ** decay。"""
        return (1 + self.factor * max(0.0, elapsed_days) / stability) ** self.decay

    def next_interval_days(self, stability: float) -> int:
        raw = (stability / self.factor) * (
            self.desired_retention ** (1 / self.decay) - 1
        )
        return max(1, min(round(raw), MAX_INTERVAL_DAYS))

    def initial_stability(self, rating: int) -> float:
        return max(self.parameters[rating - 1], STABILITY_MIN)

    def initial_difficulty(self, rating: int, *, clamp: bool = True) -> float:
        d = self.parameters[4] - math.e ** (self.parameters[5] * (rating - 1)) + 1
        return min(max(d, MIN_DIFFICULTY), MAX_DIFFICULTY) if clamp else d

    def next_difficulty(self, difficulty: float, rating: int) -> float:
        target = self.initial_difficulty(4, clamp=False)
        delta = -self.parameters[6] * (rating - 3)
        damped = difficulty + (10.0 - difficulty) * delta / 9.0
        d = self.parameters[7] * target + (1 - self.parameters[7]) * damped
        return min(max(d, MIN_DIFFICULTY), MAX_DIFFICULTY)

    def next_stability(self, difficulty: float, stability: float,
                       retrievability: float, rating: int) -> float:
        if rating == 1:
            long_term = (
                self.parameters[11]
                * difficulty ** -self.parameters[12]
                * ((stability + 1) ** self.parameters[13] - 1)
                * math.e ** ((1 - retrievability) * self.parameters[14])
            )
            short_term = stability / math.e ** (
                self.parameters[17] * self.parameters[18]
            )
            nxt = min(long_term, short_term)
        else:
            nxt = stability * (
                1
                + math.e ** self.parameters[8]
                * (11 - difficulty)
                * stability ** -self.parameters[9]
                * (math.e ** ((1 - retrievability) * self.parameters[10]) - 1)
                * (self.parameters[15] if rating == 2 else 1)
                * (self.parameters[16] if rating == 4 else 1)
            )
        return max(nxt, STABILITY_MIN)

    def short_term_stability(self, stability: float, rating: int) -> float:
        increase = (
            math.e ** (self.parameters[17] * (rating - 3 + self.parameters[18]))
            * stability ** -self.parameters[19]
        )
        if rating >= 2:
            increase = max(increase, 1.0)
        return max(stability * increase, STABILITY_MIN)

    def _next_step_interval(self, state_name: str, step: int, rating: int,
                            stability: float) -> tuple[str, int | None, timedelta]:
        steps = LEARNING_STEPS_MIN if state_name == "learning" else RELEARNING_STEPS_MIN
        if not steps or (step >= len(steps) and rating >= 2):
            return "review", None, timedelta(days=self.next_interval_days(stability))

        if rating == 1:
            return state_name, 0, timedelta(minutes=steps[0])
        if rating == 2:
            if step == 0 and len(steps) == 1:
                minutes = steps[0] * 1.5
            elif step == 0:
                minutes = (steps[0] + steps[1]) / 2.0
            else:
                minutes = steps[step]
            return state_name, step, timedelta(minutes=minutes)
        if rating == 3:
            if step + 1 == len(steps):
                return "review", None, timedelta(days=self.next_interval_days(stability))
            return state_name, step + 1, timedelta(minutes=steps[step + 1])
        return "review", None, timedelta(days=self.next_interval_days(stability))

    def review(self, state: ReviewState, grade: int, *,
               now: datetime | None = None) -> ReviewState:
        """按 FSRS-6 更新并原地返回 state（SM-2 字段语义保持兼容）。"""
        grade = max(0, min(5, int(grade)))
        explicit = state.signals.get("fsrs_rating")
        rating = explicit if isinstance(explicit, int) and 1 <= explicit <= 4 \
            else GRADE_TO_RATING[grade]

        now = now or datetime.now()
        last = None
        if state.last_review:
            try:
                last = datetime.fromisoformat(state.last_review)
            except (TypeError, ValueError):
                last = None
        elapsed_days = max(0, (now - last).days) if last else None

        stability = _as_float(state.signals.get("fsrs_stability"))
        difficulty = _as_float(state.signals.get("fsrs_difficulty"))
        state_name = state.signals.get("fsrs_state")
        if state_name not in ("learning", "review", "relearning"):
            state_name = "learning" if state.total_reviews == 0 else "review"
        step = state.signals.get("fsrs_step")
        step = step if isinstance(step, int) and step >= 0 else 0
        retrievability = None

        if stability is None or difficulty is None:
            stability = self.initial_stability(rating)
            difficulty = self.initial_difficulty(rating, clamp=True)
            state_name, step = "learning", 0
        elif elapsed_days is not None and elapsed_days < 1:
            stability = self.short_term_stability(stability, rating)
            difficulty = self.next_difficulty(difficulty, rating)
        else:
            retrievability = self.retrievability(stability, elapsed_days or 0)
            stability = self.next_stability(difficulty, stability, retrievability, rating)
            difficulty = self.next_difficulty(difficulty, rating)
            if state_name == "learning":
                state_name, step = "review", 0

        previous_state = state_name
        if rating == 1 and previous_state == "review":
            state_name, step = "relearning", 0
        state_name, step, delta = self._next_step_interval(
            state_name, step, rating, stability
        )

        state.total_reviews += 1
        state.last_review = now.isoformat()
        state.due_date = (now + delta).isoformat()
        state.interval = max(0, int(delta.total_seconds() // 86400))
        if rating == 1:
            state.repetitions = 0
            if previous_state == "review":
                state.lapses += 1
        else:
            state.repetitions += 1

        state.signals.update({
            "algorithm": "fsrs6",
            "fsrs_stability": round(stability, 4),
            "fsrs_difficulty": round(difficulty, 4),
            "fsrs_state": state_name,
            "fsrs_step": step,
            "fsrs_retrievability": (round(retrievability, 4)
                                    if retrievability is not None else None),
        })
        return state
