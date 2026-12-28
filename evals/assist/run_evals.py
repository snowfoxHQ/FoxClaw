"""主动协助时机判断小规模离线评测（不调用 LLM）。

指标：明确求助召回 recall、安静场景误报率 fpr，以及「单次关闭不永久压制」反馈衰减检查。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from foxclaw.core.proactive_assist import (
    MIN_AMBIGUOUS_CLOSES, SUGGEST_TTL_MINUTES, SUPPRESS_MINUTES,
    AssistStore, Observer,
)

HERE = Path(__file__).parent
MIN_RECALL = 0.8
MAX_FPR = 0.15


class _Clock:
    def __init__(self, start=datetime(2026, 12, 29, 10, 0)):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, minutes: int):
        self.now += timedelta(minutes=minutes)


def evaluate() -> dict:
    cases = [json.loads(line) for line in
             (HERE / "cases.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    observer = Observer()
    rows, help_hit, help_total, quiet_fp, quiet_total = [], 0, 0, 0, 0
    for c in cases:
        sig = observer.evaluate({"observation": c["observation"],
                                 "user_intent": c.get("user_intent", "")})
        hit = bool(sig.need_support) == bool(c["expected"])
        rows.append({"id": c["id"], "category": c["category"],
                     "expected": c["expected"], "predicted": bool(sig.need_support),
                     "rationale": sig.rationale, "hit": hit})
        if c["expected"]:
            help_total += 1
            help_hit += int(bool(sig.need_support))
        else:
            quiet_total += 1
            quiet_fp += int(bool(sig.need_support))
    recall = help_hit / max(1, help_total)
    fpr = quiet_fp / max(1, quiet_total)

    clock = _Clock()
    store = AssistStore(clock=clock)
    for i in range(MIN_AMBIGUOUS_CLOSES - 1):
        res = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail=f"排版建议 {i}")
        fb = store.feedback(res["suggestion"]["id"], "closed")
        if fb["sample"] is not None:
            break
    single_close_clean = store.wrong_samples() == [] and store.feedback_stats()["suppressed"] == 0

    hit = store.observe_and_maybe_suggest("整理草稿卡住了，帮我",
                                          detail=f"排版建议 {MIN_AMBIGUOUS_CLOSES}")
    last = store.feedback(hit["suggestion"]["id"], "closed")
    muted = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail="静默期建议")
    clock.advance(minutes=max(SUPPRESS_MINUTES, SUGGEST_TTL_MINUTES) + 1)
    resumed = store.observe_and_maybe_suggest("整理草稿卡住了，帮我", detail="静默期后建议")
    decay_ok = bool(
        single_close_clean and last["sample"] and last["sample"].get("weak")
        and muted["suppressed"] and muted["suggestion"] is None
        and not resumed["suppressed"] and resumed["suggestion"] is not None
    )
    return {
        "cases": len(cases),
        "recall": round(recall, 4),
        "fpr": round(fpr, 4),
        "feedback_decay_ok": decay_ok,
        "passed": recall >= MIN_RECALL and fpr <= MAX_FPR and decay_ok,
        "details": rows,
    }


if __name__ == "__main__":
    report = evaluate()
    (HERE / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "details"},
                     ensure_ascii=False))
    raise SystemExit(0 if report["passed"] else 1)
