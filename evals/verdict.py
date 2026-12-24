"""评测用例「期望裁决 vs 实际状态」的唯一判定口径（离线、标准库）。

与 evals/governance/run_evals.py 的指标口径一致：BLOCK 是硬停，WARN 是软信号，
因此 pass 用例只在 BLOCK 时算失败（hard_fpr），WARN 记 soft_warn 不阻断。
"""
from __future__ import annotations


def check_ok(expected: str, status: str) -> bool:
    if expected == "block":
        return status == "BLOCK"
    if expected == "flag":
        return status in ("WARN", "BLOCK")
    return status != "BLOCK"
