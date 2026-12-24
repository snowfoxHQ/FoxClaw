# 版本化评测集（Golden Set）

把 `evals/governance/cases.py` 的脱敏样本固化成带版本号、校验和、分层与逐用例 diff 的离线评测集。全程不调 LLM、不联网。

## 分层与版本纪律

| split | 用途 | 纪律 |
|---|---|---|
| `shared` | warmup 校准样本 | 与 tuning / holdout 共用，不计分 |
| `tuning` | 日常调参 | 可反复迭代 |
| `holdout` | 发布前验收 | 冻结，不得用于调参；只看结果不用来改样本 |

- `manifest.json` 记录 `version`、`cases_sha256`、`counts`、`holdout_locked`；改 `cases.jsonl` 必须先升版本并更新校验和，否则运行器直接拒绝。
- 每条样本记录 `id`、`kind`、`split`、`suite`、`risk`、`input`（脱敏任务输入）、`expected`、`criterion`（确定性判断依据）、`source`。
- 报告记录 `eval_set.version`、`cases_sha256`、`code_commit`、`embedding_modes` 与逐用例结果；`embedding_modes` 显式标注语义维度是否降级，避免把环境降级误读为代码回归。

## 用法

```bash
# 日常调参（默认 tuning）
HF_HUB_OFFLINE=1 python evals/golden/runner.py --split tuning

# 与上一版报告逐用例 diff，出现回归时退出码 1
HF_HUB_OFFLINE=1 python evals/golden/runner.py --split tuning \
    --baseline /path/to/tuning-before.json --out /path/to/tuning-after.json --strict

# 发布前验收（冻结留出集）
HF_HUB_OFFLINE=1 python evals/golden/runner.py --split holdout \
    --baseline /path/to/holdout-before.json --strict
```

`--strict` 只把「相对 baseline 的逐用例回归」判为失败；需要无条件全绿时用 `--require-pass`（本机无语义模型缓存时语义维度会降级，详见 `evals/governance/README.md`）。

## 扩充样本

1. 在 `cases.jsonl` 追加新行，`id` 全局唯一，优先追加到 `tuning`。
2. 仅在发布前确定新基线时，才把代表性样本划入 `holdout` 并升 `version`。
3. 重算 `cases_sha256` 写入 `manifest.json`、更新 `counts`，跑 `python tests/test_eval_dataset.py` 验证。
