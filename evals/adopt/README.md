# 预注册采纳准则 · 离线签核

改动前锁定 `criteria.json`（`manifest.json` 以 sha256 绑定），改动后按锁定的门槛逐条判定，防止看到结果后放宽标准。全程离线、只读，不修改运行时与前端。

## 准则口径

- `shadow`：与 Harness `_should_promote` 同口径（`promote_min_obs=50`、`harm_rate_bar=0.3`、`min_effect=1`），用于核对影子规则升迁。
- `evaluation`：沿用 `evals/governance` 的 `RECALL_BAR=0.80` / `FPR_BAR=0.15`，只取确定性工具维度做 recall 门，避免把语义嵌入降级误判为代码回归；归因对比若提供，不得新增加剧的接管/策略拒绝/待确认阻塞类。

## 用法

```bash
# 1. 改动前：锁定准则（criteria.json + manifest.json），不在看到候选结果后再改
# 2. 改动后：带基线跑 tuning 与 holdout，产出逐用例 diff
HF_HUB_OFFLINE=1 python evals/golden/runner.py --split tuning \
    --baseline <tuning-before.json> --out <tuning-after.json> --strict
HF_HUB_OFFLINE=1 python evals/golden/runner.py --split holdout \
    --baseline <holdout-before.json> --out <holdout-after.json> --strict

# 3. 按预注册准则签核（可选 --attribution / --policy 核对）
python evals/adopt/check.py \
    --tuning <tuning-after.json> --holdout <holdout-after.json> \
    --out <decision.json> --strict
```

决策三态：`ADOPT`（全部必需门通过）/ `REJECT`（任一门失败）/ `INSUFFICIENT`（必需报告或 diff 缺失，不放行）。`--strict` 仅在 `ADOPT` 时返回 0。
