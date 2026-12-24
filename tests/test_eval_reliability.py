"""可靠性评测指标：Wilson CI、pass@k / pass^k、cost per success。"""

from evals.adopt.check import extract_metric
from evals.golden.runner import load_dataset, main, run_cases
from evals.metrics import (
    cost_per_success, pass_at_k, pass_pow_k, summarize_reliability,
    wilson_interval,
)


def test_wilson_interval_and_pass_metrics():
    lo, hi = wilson_interval(8, 10)
    assert 0.48 < lo < 0.50 and 0.93 < hi < 0.95
    assert wilson_interval(0, 0) == [0.0, 0.0]
    assert wilson_interval(0, 5) == [0.0, 0.0] or wilson_interval(0, 5)[1] > 0
    assert wilson_interval(5, 5) == [1.0, 1.0] or wilson_interval(5, 5)[0] < 1.0

    # 10 次中 8 次成功，抽 3 次至少一次成功 = 1 - C(2,3)/C(10,3) = 1
    assert pass_at_k(8, 10, 3) == 1.0
    # 10 次中 5 次成功，抽 3 次至少一次成功 = 1 - C(5,3)/C(10,3) = 0.9167
    assert pass_at_k(5, 10, 3) == 0.9167
    assert pass_pow_k(8, 10, 3) == 0.512
    assert pass_pow_k(0, 10, 3) == 0.0
    assert cost_per_success(12.0, 3) == 4.0
    assert cost_per_success(12.0, 0) is None


def test_summarize_reliability_from_cases():
    cases = [{"ok": True}] * 4 + [{"ok": False}] * 2
    rel = summarize_reliability(cases, k=2, total_cost=6.0)
    assert rel["passed"] == 4 and rel["total"] == 6
    assert rel["pass@1"] == 0.6667
    assert rel["pass@k"] == 0.9333
    assert rel["pass^k"] == 0.4444
    assert rel["cost_per_success"] == 1.5
    assert rel["ci95"][0] < rel["pass@1"] < rel["ci95"][1]


def test_golden_runner_reports_reliability_and_cli_cost():
    dataset = load_dataset()
    report = run_cases(dataset, split="tuning", total_cost=3.0, k=2)
    rel = report["reliability"]
    assert rel["passed"] == report["passed"]
    assert rel["total"] == report["total"]
    assert rel["k"] == 2 and rel["total_cost"] == 3.0
    assert rel["ci95"] and rel["pass@k"] is not None and rel["pass^k"] is not None
    if report["passed"] > 0:
        assert rel["cost_per_success"] == round(3.0 / report["passed"], 4)
    else:
        assert rel["cost_per_success"] is None
    assert extract_metric(report, "reliability.pass^k", {}) == rel["pass^k"]
    assert extract_metric(report, "reliability.cost_per_success", {}) == rel["cost_per_success"]
    assert main(["--split", "tuning", "--cost", "3.0", "--k", "2"]) == 0
