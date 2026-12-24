"""
Foxclaw 学习子系统 — 间隔重复引擎(固化层)
默认实现 SM-2 算法(Anki 核心算法的经典版本),可选 FSRS-6 调度。
核心思想:学习是时间连续系统——追踪每个知识点的记忆强度随时间衰减,
在最佳时机安排复习,让"越用越熟"变成可计算的机制。
"""

from datetime import datetime, timedelta
from .models import ReviewState
from .fsrs6 import Fsrs6Scheduler


class SpacedRepetition:
    """间隔重复调度器:默认 SM-2,可按卡片或实例切到 FSRS-6。

    评分 grade(0~5):
      0-2 = 没记住(算 lapse,重置间隔)
      3   = 勉强记住
      4   = 记住了
      5   = 完美回忆

    启用 FSRS-6 的两种方式:
      - ``SpacedRepetition(algorithm="fsrs6")``:全体走 FSRS-6;
      - ``state.signals["algorithm"] = "fsrs6"``:单张卡走 FSRS-6
        (``/api/review/grade`` 的 ``signals`` 即可 opt-in)。
    """

    def __init__(self, algorithm: str = "sm2", desired_retention: float = 0.9):
        if algorithm not in ("sm2", "fsrs6"):
            raise ValueError(f"未知调度算法:{algorithm}")
        self.algorithm = algorithm
        self.fsrs = Fsrs6Scheduler(desired_retention=desired_retention)

    def review(self, state: ReviewState, grade: int, *,
               algorithm: str | None = None) -> ReviewState:
        """根据本次回忆质量更新间隔重复状态,返回更新后的 state。"""
        chosen = algorithm or state.signals.get("algorithm") or self.algorithm
        if chosen == "fsrs6":
            return self.fsrs.review(state, grade)
        return self._review_sm2(state, grade)

    @staticmethod
    def _review_sm2(state: ReviewState, grade: int) -> ReviewState:
        grade = max(0, min(5, int(grade)))
        now = datetime.now()
        state.total_reviews += 1
        state.last_review = now.isoformat()

        if grade < 3:
            state.repetitions = 0
            state.interval = 1
            state.lapses += 1
        else:
            if state.repetitions == 0:
                state.interval = 1
            elif state.repetitions == 1:
                state.interval = 6
            else:
                state.interval = round(state.interval * state.ease_factor)
            state.repetitions += 1

        ef = state.ease_factor + (0.1 - (5 - grade) * (0.08 + (5 - grade) * 0.02))
        state.ease_factor = max(1.3, round(ef, 3))

        state.due_date = (now + timedelta(days=state.interval)).isoformat()
        return state

    @staticmethod
    def due_items(states: list) -> list:
        """返回所有到期需复习的状态,按掌握度升序(最弱的先复习)。"""
        due = [s for s in states if s.is_due]
        return sorted(due, key=lambda s: s.mastery)

    @staticmethod
    def forgetting_risk(states: list, horizon_days: int = 3) -> list:
        """遗忘风险检测(对应财务异常检测):
        即将到期且掌握度低的知识点 = 高遗忘风险。"""
        risky = []
        for s in states:
            if s.days_until_due <= horizon_days and s.mastery < 0.5:
                risky.append({
                    "item_id": s.item_id,
                    "mastery": s.mastery,
                    "days_until_due": s.days_until_due,
                    "lapses": s.lapses,
                    "risk": round((1 - s.mastery) * (1 if s.is_due else 0.6), 3),
                    "reason": f"掌握度仅 {s.mastery},"
                              + ("已到期" if s.is_due else f"{s.days_until_due} 天内到期"),
                })
        return sorted(risky, key=lambda x: -x["risk"])

    @staticmethod
    def learning_load(states: list, days: int = 7) -> dict:
        """学习负荷(对应财务烧钱速度):未来 N 天的复习量。"""
        from collections import defaultdict
        by_day: defaultdict[int, int] = defaultdict(int)
        for s in states:
            d = s.days_until_due
            if 0 <= d <= days:
                by_day[d] += 1
            elif d < 0:
                by_day[0] += 1
        total_due = sum(by_day.values())
        return {
            "window_days": days,
            "total_due": total_due,
            "daily_avg": round(total_due / days, 1),
            "by_day": dict(sorted(by_day.items())),
            "overdue": sum(1 for s in states if s.is_due),
        }
