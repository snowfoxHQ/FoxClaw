"""预注册采纳准则 · 离线签核（决策影子）。

改动前锁定 criteria.json（sha256 绑定），改动后跑 tuning/holdout/归因，
本脚本按锁定的准则逐条判定 ADOPT / REJECT / INSUFFICIENT，防止事后放宽门槛。
可选 --policy 读取 policy YAML 的 shadow_rules，按同一预注册门槛复算
promote/discard/observe 并与运行时 history 对照。全程离线、只读。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ROOT = Path(__file__).resolve().parent
_OPS = {"<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b, "==": lambda a, b: a == b}


def load_criteria(path: str | Path | None = None) -> tuple[dict, str]:
    root = Path(path).resolve().parent if path else ROOT
    mpath = Path(path) if path else root / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    cpath = root / manifest["criteria_file"]
    raw = cpath.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != manifest["criteria_sha256"]:
        raise ValueError(
            f"采纳准则校验和不匹配({manifest['version']}): "
            f"manifest={manifest['criteria_sha256']} 实际={sha}；预注册准则不得事后改动。")
    return json.loads(raw.decode("utf-8")), sha


def evaluate_shadow(shadow: dict, criteria: dict) -> str:
    """按预注册门槛复算影子规则判定（对齐 Harness._should_promote）。"""
    cfg = criteria["shadow"]
    obs = int(shadow.get("observations", 0) or 0)
    if obs < cfg["promote_min_obs"]:
        return "observe"
    wb = int(shadow.get("would_block", 0) or 0)
    wp = int(shadow.get("would_pass", 0) or 0)
    if wb / max(obs, 1) > cfg["harm_rate_bar"]:
        return "discard"
    if wb + wp < cfg["min_effect"]:
        return "discard"
    return "promote"


def extract_metric(report: dict, metric: str, criteria: dict) -> float | None:
    if metric == "diff.regressed_count":
        diff = report.get("diff")
        return None if not isinstance(diff, dict) else len(diff.get("regressed") or [])
    if metric == "max_hard_fpr":
        vals = [v.get("hard_fpr") for v in (report.get("by_suite") or {}).values()
                if isinstance(v, dict) and v.get("hard_fpr") is not None]
        return max(vals) if vals else None
    if metric == "worsened_blockers":
        cmp = report.get("comparison")
        if not isinstance(cmp, dict):
            return None
        blockers = set(criteria["evaluation"]["blocker_categories"])
        return len(set(cmp.get("worsened") or []) & blockers)
    cur = report
    for key in metric.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return float(cur) if isinstance(cur, (int, float)) and not isinstance(cur, bool) else None


def check_shadow_policy(policy: dict, criteria: dict) -> list[dict]:
    out = []
    history = policy.get("history") or []
    for rule in policy.get("shadow_rules") or []:
        sh = rule.get("shadow") or {}
        if sh.get("status") != "observing":
            continue
        expected = evaluate_shadow(sh, criteria)
        rid = str(rule.get("id") or "")
        actual = next((h.get("event") for h in reversed(history)
                       if h.get("rule_id") == rid and h.get("event") in ("promote", "discard")), None)
        if expected in ("promote", "discard"):
            matches = actual == expected
        else:
            matches = actual is None or actual == expected
        out.append({
            "rule_id": rid, "observations": sh.get("observations", 0),
            "would_block": sh.get("would_block", 0), "would_pass": sh.get("would_pass", 0),
            "expected": expected, "runtime_event": actual,
            "matches_runtime": matches,
        })
    return out


def sign(criteria: dict, criteria_sha256: str, *, tuning: dict | None = None,
         holdout: dict | None = None, attribution: dict | None = None,
         policy: dict | None = None) -> dict:
    inputs = {
        "tuning": _report_id(tuning), "holdout": _report_id(holdout),
        "attribution": {"version": attribution.get("version")} if attribution else None,
    }
    sources = {"tuning": tuning, "holdout": holdout, "attribution": attribution}
    checks = []
    for rule in criteria["evaluation"]["rules"]:
        rep = sources.get(rule["scope"])
        val = extract_metric(rep, rule["metric"], criteria) if rep else None
        op = rule["op"]
        if val is None:
            status = "SKIP" if not rule.get("required") else "INSUFFICIENT"
            detail = "未提供所需基线对比或该指标缺失"
        else:
            ok = _OPS[op](val, rule["value"])
            status = "PASS" if ok else "FAIL"
            detail = f"{rule['metric']}={val} {op} {rule['value']}"
        checks.append({"id": rule["id"], "scope": rule["scope"], "status": status,
                       "expected": f"{op} {rule['value']}", "actual": val,
                       "required": bool(rule.get("required")), "detail": detail,
                       "reason": rule["reason"]})
    states = {c["status"] for c in checks}
    decision = "REJECT" if "FAIL" in states else (
        "INSUFFICIENT" if "INSUFFICIENT" in states else "ADOPT")
    out = {
        "decided_at": datetime.now(timezone.utc).isoformat(),
        "criteria": {"version": criteria["version"], "sha256": criteria_sha256},
        "inputs": inputs,
        "checks": checks,
        "decision": decision,
    }
    if policy is not None:
        out["shadow"] = check_shadow_policy(policy, criteria)
    return out


def _report_id(rep: dict | None) -> dict | None:
    if not rep:
        return None
    es = rep.get("eval_set") or {}
    return {"version": es.get("version"), "split": es.get("split"),
            "cases_sha256": es.get("cases_sha256"), "code_commit": rep.get("code_commit"),
            "embedding_modes": rep.get("embedding_modes")}


def _print_summary(decision: dict):
    print("=" * 60)
    print(f"Foxclaw · 预注册采纳准则签核 [criteria={decision['criteria']['version']} "
          f"{decision['criteria']['sha256'][:12]}]")
    print("=" * 60)
    for c in decision["checks"]:
        mark = {"PASS": "✓", "FAIL": "✗", "INSUFFICIENT": "?", "SKIP": "-"}[c["status"]]
        print(f"  {mark} {c['id']:<24} {c['status']:<13} {c['detail']}")
    if "shadow" in decision:
        print("-" * 60)
        for s in decision["shadow"]:
            print(f"  · shadow {s['rule_id']}: {s['expected']} "
                  f"(runtime={s['runtime_event'] or '未升迁'}, "
                  f"一致={s['matches_runtime']})")
    print("=" * 60)
    print(f"决策: {decision['decision']}")
    print("=" * 60)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="预注册采纳准则 · 离线签核")
    p.add_argument("--criteria", help="manifest.json 路径（默认 evals/adopt/manifest.json）")
    p.add_argument("--tuning", help="golden tuning 报告（需含 --baseline 产生的 diff）")
    p.add_argument("--holdout", help="golden holdout 报告（需含 --baseline 产生的 diff）")
    p.add_argument("--attribution", help="attribution 报告（可选，需含 comparison）")
    p.add_argument("--policy", help="policy YAML（可选，核对 shadow_rules 双轨升迁）")
    p.add_argument("--out", help="签核记录输出路径")
    p.add_argument("--strict", action="store_true", help="非 ADOPT 时返回 1")
    args = p.parse_args(argv)

    criteria, sha = load_criteria(args.criteria)
    load = lambda path: json.loads(Path(path).read_text(encoding="utf-8")) if path else None
    policy = None
    if args.policy:
        import yaml
        policy = yaml.safe_load(Path(args.policy).read_text(encoding="utf-8")) or {}
    decision = sign(criteria, sha,
                    tuning=load(args.tuning), holdout=load(args.holdout),
                    attribution=load(args.attribution), policy=policy)
    _print_summary(decision)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(decision, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"签核记录: {out}")
    return 1 if (args.strict and decision["decision"] != "ADOPT") else 0


if __name__ == "__main__":
    sys.exit(main())
