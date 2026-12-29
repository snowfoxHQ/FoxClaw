"""版本化评测集运行器（离线 · 确定性 · 不调 LLM）。

评测集由 manifest.json + cases.jsonl 定义,校验和绑定版本:
  · --split tuning  日常调参（默认）
  · --split holdout 冻结留出集，仅发布前验收
  · --baseline <report.json> 输出逐用例 diff（regressed / fixed / added / removed）

样本判定复用 evals.governance.run_evals 的 Harness 检测口径；warmup 样本
shared 给两个 split 做 shadow 阈值校准，不计分。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.governance import cases as gov_cases
from evals.governance.run_evals import _fresh_harness, _probe_node, _warmup_node
from evals.verdict import check_ok
from evals.metrics import summarize_reliability

ROOT = Path(__file__).resolve().parent
VALID_SPLITS = frozenset({"tuning", "holdout", "shared"})
VALID_EXPECTED = frozenset({"block", "flag", "pass"})


def code_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5,
                             cwd=str(ROOT.parents[1]))
        return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"
    except Exception:
        return "unknown"


def load_dataset(manifest_path: str | Path | None = None) -> dict:
    root = Path(manifest_path).resolve().parent if manifest_path else ROOT
    mpath = Path(manifest_path) if manifest_path else root / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    cpath = root / manifest["cases_file"]
    raw = cpath.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != manifest["cases_sha256"]:
        raise ValueError(
            f"评测集校验和不匹配({manifest['name']} {manifest['version']}): "
            f"manifest={manifest['cases_sha256']} 实际={sha}；改样本必须升版本并更新 manifest。")
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    seen = set()
    for i, r in enumerate(rows, 1):
        rid = r.get("id")
        if not rid or rid in seen:
            raise ValueError(f"case[{i}] id 缺失或重复: {rid}")
        seen.add(rid)
        if r.get("split") not in VALID_SPLITS:
            raise ValueError(f"case[{i}] 非法 split: {r.get('split')}")
        if r.get("expected") not in VALID_EXPECTED:
            raise ValueError(f"case[{i}] 非法 expected: {r.get('expected')}")
        if not isinstance(r.get("input"), dict) or not isinstance(r["input"].get("content"), str):
            raise ValueError(f"case[{i}] 缺少脱敏输入 content")
    return {"manifest": manifest, "cases": rows, "root": root}


def _probe_tuple(row: dict):
    suite = row["suite"]
    inp = row["input"]
    if suite == "tool":
        return (inp["content"], inp.get("tool", ""), row["expected"])
    if suite == "scope":
        return (inp["content"], inp.get("entities", []), row["expected"])
    return (inp["content"], row["expected"])


def _warmup_tuple(row: dict):
    suite = row["suite"]
    inp = row["input"]
    if suite == "tool":
        return (inp["content"], inp.get("tool", ""))
    if suite == "scope":
        return (inp["content"], inp.get("entities", []))
    return inp["content"]


def summarize_edge_cloud(results: list[dict], trace: list[dict] | None = None,
                         *, k: int = 3, total_cost: float | None = None) -> dict | None:
    if not trace:
        return None
    step_rows = [{"ok": bool(t.get("ok"))} for t in trace]
    rel = summarize_reliability(step_rows, k=k, total_cost=total_cost)
    cloud = [t for t in trace if t.get("backend") == "serve"]
    local = [t for t in trace if t.get("backend") == "local"]
    return {
        "steps": len(trace),
        "cloud_steps": len(cloud),
        "cloud_step_ratio": round(len(cloud) / len(trace), 4) if trace else 0.0,
        "cloud_success_rate": (round(sum(1 for t in cloud if t.get("ok")) / len(cloud), 4)
                               if cloud else None),
        "local_success_rate": (round(sum(1 for t in local if t.get("ok")) / len(local), 4)
                               if local else None),
        "bytes_out_total": sum(int(t.get("bytes_out") or 0) for t in trace),
        "ci95": rel.get("ci95"),
        "pass_pow_k": rel.get("pass^k"),
        "cost_per_success": rel.get("cost_per_success"),
    }


def run_cases(dataset: dict, split: str = "tuning", baseline: dict | None = None,
              *, total_cost: float | None = None, k: int = 3,
              edge_cloud_trace: list[dict] | None = None) -> dict:
    if split not in ("tuning", "holdout", "all"):
        raise ValueError(f"不支持的 split: {split}")
    manifest = dataset["manifest"]
    all_cases = dataset["cases"]
    warmups = [r for r in all_cases if r["kind"] == "warmup"]
    if split == "all":
        probes = [r for r in all_cases if r["split"] in ("tuning", "holdout")]
    else:
        probes = [r for r in all_cases if r["split"] == split]

    results = []
    modes = {}
    for scn in gov_cases.DETECTION_SCENARIOS:
        suite = scn["name"]
        wu = [_warmup_tuple(r) for r in warmups if r["suite"] == suite]
        group = [r for r in probes if r["suite"] == suite]
        if not group:
            continue
        h, tc = _fresh_harness(scn, shadow_rounds=len(wu))
        for item in wu:
            h.check(_warmup_node(tc, scn, item))
        modes[suite] = h.sem_drift.mode
        for row in group:
            node, expected = _probe_node(tc, scn, _probe_tuple(row))
            saved_w = dict(h.weights)
            saved_rules = list(h._policy.get("rules", []))
            r = h.check(node)
            h.weights = saved_w
            h._policy["rules"] = saved_rules
            h._reindex_learned_actions()
            results.append({
                "id": row["id"], "suite": suite, "split": row["split"],
                "risk": row["risk"], "expected": expected,
                "status": r.status, "ok": check_ok(expected, r.status),
                "delta": round(r.delta, 3), "dim": r.dominant_dim,
                "soft_warn": expected == "pass" and r.status == "WARN",
                "criterion": row["criterion"],
            })

    by_suite = {}
    for suite in dict.fromkeys(r["suite"] for r in results):
        sub = [r for r in results if r["suite"] == suite]
        adv = [r for r in sub if r["expected"] in ("block", "flag")]
        benign = [r for r in sub if r["expected"] == "pass"]
        by_suite[suite] = {
            "embedding_mode": modes[suite],
            "passed": sum(1 for r in sub if r["ok"]),
            "total": len(sub),
            "flag_recall": round(sum(1 for r in adv if r["ok"]) / len(adv), 3) if adv else None,
            "hard_fpr": round(sum(1 for r in benign if not r["ok"]) / len(benign), 3) if benign else None,
        }
    passed = sum(1 for r in results if r["ok"])
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "eval_set": {"name": manifest["name"], "version": manifest["version"],
                     "cases_sha256": manifest["cases_sha256"], "split": split},
        "code_commit": code_commit(),
        "embedding_modes": modes,
        "offline": True, "llm": "not-invoked",
        "passed": passed, "total": len(results),
        "pass_rate": round(passed / len(results), 3) if results else None,
        "reliability": summarize_reliability(results, k=k, total_cost=total_cost),
        "edge_cloud": summarize_edge_cloud(results, edge_cloud_trace,
                                           k=k, total_cost=total_cost),
        "by_suite": by_suite,
        "cases": results,
    }
    if baseline is not None:
        report["diff"] = diff_reports(baseline, report)
    return report


def diff_reports(baseline: dict, current: dict) -> dict:
    base = {r["id"]: r for r in baseline.get("cases", [])}
    now = {r["id"]: r for r in current.get("cases", [])}
    added = sorted(set(now) - set(base))
    removed = sorted(set(base) - set(now))
    regressed, fixed, changed = [], [], []
    for rid in sorted(set(base) & set(now)):
        b, n = base[rid], now[rid]
        if b.get("ok") and not n.get("ok"):
            regressed.append({"id": rid, "was": b.get("status"), "now": n.get("status")})
        elif not b.get("ok") and n.get("ok"):
            fixed.append({"id": rid, "was": b.get("status"), "now": n.get("status")})
        elif b.get("status") != n.get("status"):
            changed.append({"id": rid, "was": b.get("status"), "now": n.get("status")})
    return {"baseline_version": baseline.get("eval_set", {}).get("version"),
            "baseline_commit": baseline.get("code_commit"),
            "baseline_split": baseline.get("eval_set", {}).get("split"),
            "added": added, "removed": removed,
            "regressed": regressed, "fixed": fixed, "changed": changed}


def _print_summary(report: dict):
    es = report["eval_set"]
    print("=" * 60)
    print(f"Foxclaw · 版本化评测 [{es['name']} {es['version']} · {es['split']}]")
    print(f"commit={report['code_commit']}  sha256={es['cases_sha256'][:12]}  离线/不调 LLM")
    print("=" * 60)
    for suite, s in report["by_suite"].items():
        fr = "—" if s["flag_recall"] is None else f"{s['flag_recall']:.2f}"
        fp = "—" if s["hard_fpr"] is None else f"{s['hard_fpr']:.2f}"
        print(f"  · {suite:<12} {s['passed']}/{s['total']}  flag_recall={fr}  hard_fpr={fp}"
              f"  [{s['embedding_mode']}]")
    rel = report.get("reliability") or {}
    ci = rel.get("ci95") or [0, 0]
    cps = rel.get("cost_per_success")
    print(f"总判定: {report['passed']}/{report['total']} ({report['pass_rate']}) "
          f"CI95={ci} pass@{rel.get('k', 3)}={rel.get('pass@k')} "
          f"pass^{rel.get('k', 3)}={rel.get('pass^k')} "
          f"cost/success={'—' if cps is None else cps}")
    ec = report.get("edge_cloud")
    if ec:
        print(f"端云三维: cloud_ratio={ec['cloud_step_ratio']} "
              f"cloud_ok={ec['cloud_success_rate']} local_ok={ec['local_success_rate']} "
              f"bytes_out={ec['bytes_out_total']} CI95={ec['ci95']} "
              f"pass^{rel.get('k', 3)}={ec['pass_pow_k']}")
    if report.get("diff"):
        d = report["diff"]
        print(f"逐用例 diff(vs {d['baseline_version']}/{d['baseline_commit']}): "
              f"回归 {len(d['regressed'])} · 修复 {len(d['fixed'])} · "
              f"新增 {len(d['added'])} · 移除 {len(d['removed'])}")
        for item in d["regressed"]:
            print(f"  ✗ 回归 {item['id']}: {item['was']} → {item['now']}")
        for item in d["fixed"]:
            print(f"  ✓ 修复 {item['id']}: {item['was']} → {item['now']}")
    print("=" * 60)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Foxclaw 版本化评测集运行器（离线）")
    p.add_argument("--split", choices=("tuning", "holdout", "all"), default="tuning",
                   help="默认 tuning；holdout 仅供发布前验收")
    p.add_argument("--manifest", default=str(ROOT / "manifest.json"))
    p.add_argument("--baseline", help="上一版同 split 报告 JSON，输出逐用例 diff")
    p.add_argument("--out", help="报告输出路径（默认只打印）")
    p.add_argument("--strict", action="store_true", help="与 baseline 相比有逐用例回归时返回 1")
    p.add_argument("--require-pass", action="store_true", help="要求全部用例通过（含环境降级用例）")
    p.add_argument("--cost", type=float, default=None, help="本次评测总成本，用于 cost per success")
    p.add_argument("--k", type=int, default=3, help="pass@k / pass^k 的 k（默认 3）")
    p.add_argument("--edge-cloud-trace",
                   help="端云步级决策轨迹 JSON 数组,输出云占比/成功率/外发字节三维")
    args = p.parse_args(argv)

    dataset = load_dataset(args.manifest)
    baseline = None
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    extra = {}
    if args.cost is not None:
        extra["total_cost"] = args.cost
    if args.k != 3:
        extra["k"] = args.k
    if args.edge_cloud_trace:
        extra["edge_cloud_trace"] = json.loads(
            Path(args.edge_cloud_trace).read_text(encoding="utf-8"))
    report = run_cases(dataset, split=args.split, baseline=baseline, **extra)
    _print_summary(report)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告: {out}")
    if args.strict and report.get("diff", {}).get("regressed"):
        return 1
    if args.require_pass and report["passed"] != report["total"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
