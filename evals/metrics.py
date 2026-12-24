"""评测可靠性指标（标准库 · 离线 · 与 pass^k / Wilson CI 口径一致）。

  pass@1      单次成功率（点估计）
  ci95        pass@1 的 Wilson 95% 置信区间（小样本必需）
  pass@k      n 次独立/无放回样本中任取 k 次至少一次成功的无偏估计
  pass^k      k 次全部成功的生产可靠性估计（τ-bench 口径）
  cost_per_success  总成本 ÷ 成功次数；无成功时为 None（不伪造 0）
"""
from __future__ import annotations

import math


def wilson_interval(passed: int, total: int, z: float = 1.96) -> list[float]:
    """Wilson score 区间；total=0 返回 [0.0, 0.0]。"""
    n = int(total)
    if n <= 0:
        return [0.0, 0.0]
    p = max(0, min(int(passed), n)) / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    radius = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, center - radius), 4),
            round(min(1.0, center + radius), 4)]


def pass_at_k(passed: int, total: int, k: int = 3) -> float:
    """从 n 个样本无放回抽 k 个，至少一次成功的无偏估计。"""
    n, c, k = int(total), max(0, min(int(passed), int(total))), max(1, int(k))
    if n <= 0:
        return 0.0
    if k > n:
        return 1.0 if c > 0 else 0.0
    if n - c < k:
        return 1.0
    return round(1.0 - math.comb(n - c, k) / math.comb(n, k), 4)


def pass_pow_k(passed: int, total: int, k: int = 3) -> float:
    """k 次都成功的概率估计（生产可靠性）。"""
    n = int(total)
    if n <= 0:
        return 0.0
    return round((max(0, min(int(passed), n)) / n) ** max(1, int(k)), 4)


def cost_per_success(total_cost: float | None, passed: int) -> float | None:
    if total_cost is None or passed <= 0:
        return None
    return round(float(total_cost) / int(passed), 4)


def summarize_reliability(cases: list[dict], *, k: int = 3,
                          total_cost: float | None = None) -> dict:
    rows = [r for r in (cases or []) if isinstance(r, dict) and "ok" in r]
    n = len(rows)
    c = sum(1 for r in rows if r["ok"])
    return {
        "k": max(1, int(k)),
        "passed": c,
        "total": n,
        "pass@1": round(c / n, 4) if n else None,
        "ci95": wilson_interval(c, n),
        "pass@k": pass_at_k(c, n, k),
        "pass^k": pass_pow_k(c, n, k),
        "total_cost": None if total_cost is None else round(float(total_cost), 4),
        "cost_per_success": cost_per_success(total_cost, c),
    }
