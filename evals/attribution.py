"""离线失败聚类归因（读取既有轨迹/日志/报告，不重跑、不调 LLM、不联网）。

输入：本地 .jsonl / .json 文件或目录，自动识别以下既有产物：
  · task_log.jsonl（recovery 的 start/finish/step/interrupted 事件）
  · cua_telemetry JSONL（status/denied/error_kind/action）
  · tool_trace（stage=failed / executed.steps）
  · finish_gate / verify 报告（status=FAIL/UNKNOWN + failures）
  · cua_stream 结果（status + trace 事件）
  · evals/golden 与 evals/governance 报告（逐用例结果）

输出：确定性标签聚类的 Top N 类别、占比、按版本分布与脱敏样例；
      支持 --baseline 做两版计数对比（改善/恶化/新增/消失）。
"""
from __future__ import annotations

import argparse
import json
import re
from functools import lru_cache
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
_SAFE_FIELDS = (
    "_source", "_line", "_version", "task_id", "run_id", "action_id", "id",
    "action", "tool", "command_type", "status", "code", "level", "event",
    "stage", "check", "ref", "error_kind", "reason", "expected", "suite",
    "denied", "confirmed", "soft_warn",
)
_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{6,}|(?i:confirm_nonce|lease_token|api_key)\s*[:=]\s*\S+)")
_FAIL_STATUSES = frozenset({
    "blocked", "denied", "failed", "execution_failed", "execution_error",
    "rejected_command", "cancelled", "plan_stale", "validation_failed",
    "error", "live_inactive", "wait_failed", "timeout", "confirm_required",
    "FAIL", "UNKNOWN", "FAILED", "BLOCKED", "INTERRUPTED", "DEGRADED", "STUB",
})
_TRACE_EVENTS = frozenset({
    "cancelled", "plan_stale", "validation_failed", "confirm_required",
    "wait_failed", "blocked", "execution_error", "invalid_command",
    "interrupted", "failed", "checkpoint_failed",
})


def _clean(value, limit: int = 200) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))
    text = " ".join(text.split())
    return _SECRET_RE.sub("***", text)[:limit]


def _safe_example(rec: dict) -> dict:
    return {k: _clean(rec[k]) for k in _SAFE_FIELDS
            if k in rec and rec[k] is not None and rec[k] != ""}


def _signals(rec: dict) -> str:
    parts = [str(rec.get(k) or "") for k in
             ("status", "code", "level", "event", "stage", "error_kind", "error",
              "reason", "check", "result", "state")]
    return " ".join(parts).lower()


def classify(rec: dict) -> tuple[str, dict] | None:
    """返回 (确定性失败类别, 脱敏证据)；非失败记录返回 None。"""
    if not isinstance(rec, dict):
        return None
    if rec.get("_kind") in ("eval_case", "eval_check"):
        cat = "eval_case_failed" if rec["_kind"] == "eval_case" else "eval_check_failed"
        return cat, _safe_example(rec)
    s = _signals(rec)
    ev = _safe_example(rec)

    if "user_takeover" in s or "用户接管" in s or "用户已接管" in s:
        return "user_takeover", ev
    if (rec.get("status") in ("cancelled", "CANCELLED")
            or rec.get("event") in ("cancelled", "takeover")):
        return "user_takeover", ev
    if rec.get("code") == "nonce_reject" or ("nonce" in s and "reject" in s):
        return "nonce_rejected", ev
    if (rec.get("status") == "confirm_required"
            or rec.get("event") == "confirm_required"
            or rec.get("code") in ("confirm", "confirm_required")
            or rec.get("level") == "confirm"):
        return "confirm_pending", ev
    if (rec.get("denied") is True or rec.get("level") in ("deny", "blocked")
            or rec.get("status") in ("blocked", "denied", "rejected_command", "BLOCKED")):
        return "policy_denied", ev
    if "validation_failed" in s or rec.get("event") == "validation_failed":
        return "validation_failed", ev
    if "plan_stale" in s or rec.get("event") == "plan_stale":
        return "plan_stale", ev
    if "timeout" in s or "超时" in s or rec.get("error_kind") == "Timeout":
        return "tool_timeout", ev
    if (rec.get("failures") or rec.get("status") == "FAIL"
            or rec.get("check") and rec.get("status") != "PASS"):
        return "verify_failed", ev
    if rec.get("status") == "UNKNOWN":
        return "finish_gate_unknown", ev
    if rec.get("event") == "interrupted" or rec.get("status") == "INTERRUPTED":
        return "task_interrupted", ev
    if rec.get("status") in ("DEGRADED", "STUB") or rec.get("state") in ("DEGRADED", "STUB"):
        return "model_degraded", ev
    if rec.get("event") == "checkpoint_failed":
        return "checkpoint_failed", ev
    if rec.get("event") == "finish" and rec.get("status") not in ("done", "completed", "PASS", None):
        return "task_failed", ev
    if (rec.get("stage") == "failed"
            or rec.get("status") in _FAIL_STATUSES
            or rec.get("event") in _TRACE_EVENTS
            or rec.get("error_kind")):
        return "tool_failed", ev
    return None


@lru_cache(maxsize=1)
def code_version() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5, cwd=str(ROOT))
        return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"
    except Exception:
        return "unknown"


def _expand_json(obj, source: str, version: str | None) -> list[dict]:
    """把结构化报告展开为扁平失败候选记录。"""
    out: list[dict] = []
    if isinstance(obj, list):
        for item in obj:
            out.extend(_expand_json(item, source, version))
        return out
    if not isinstance(obj, dict):
        return out
    v = version or obj.get("code_commit") or obj.get("commit") or code_version()
    base = {"_source": source, "_version": str(v)}

    if isinstance(obj.get("cases"), list):
        es = obj.get("eval_set") or {}
        for c in obj["cases"]:
            if not isinstance(c, dict):
                continue
            if c.get("ok") is False:
                out.append({**base, **c, "_kind": "eval_case",
                            "status": c.get("status", ""), "reason": c.get("criterion", "")})
        if isinstance(obj.get("diff"), dict):
            for item in obj["diff"].get("regressed") or []:
                out.append({**base, "_kind": "eval_case", "id": item.get("id"),
                            "status": f"{item.get('was')}→{item.get('now')}",
                            "reason": f"eval_set={es.get('version')} 回归"})
        return out

    if isinstance(obj.get("detection"), dict):
        for suite, d in obj["detection"].items():
            if not isinstance(d, dict):
                continue
            for p in d.get("per_probe") or []:
                if not isinstance(p, dict):
                    continue
                exp, status = p.get("expected"), p.get("status")
                ok = (status == "BLOCK") if exp == "block" else (
                    status in ("WARN", "BLOCK") if exp == "flag" else status != "BLOCK")
                if not ok:
                    out.append({**base, "_kind": "eval_case", "suite": suite,
                                "expected": exp, "status": status,
                                "id": p.get("content", "")[:40]})
        for k, ok in (obj.get("checks") or {}).items():
            if ok is False:
                out.append({**base, "_kind": "eval_check", "check": k,
                            "status": "FAIL", "reason": f"check={k} 未达标"})
        return out

    if isinstance(obj.get("failures"), list):
        for f in obj["failures"]:
            if isinstance(f, dict):
                out.append({**base, **f, "status": "FAIL"})
        if obj.get("status") == "UNKNOWN":
            out.append({**base, "status": "UNKNOWN"})
        return out

    if isinstance(obj.get("trace"), list):
        for t in obj["trace"]:
            if isinstance(t, dict) and t.get("event") in _TRACE_EVENTS:
                out.append({**base, **t})
        if not any(classify(r) for r in out) and obj.get("status") in _FAIL_STATUSES:
            out.append({**base, **{k: v for k, v in obj.items() if k != "trace"}})
        return out

    if isinstance(obj.get("tool_trace"), list):
        for t in obj["tool_trace"]:
            if isinstance(t, dict):
                out.extend(_expand_json(t, source, version))
        return out

    if isinstance(obj.get("steps"), list) and obj.get("stage") == "executed":
        for st in obj["steps"]:
            if isinstance(st, dict) and (st.get("stage") == "failed"
                                        or st.get("status") in _FAIL_STATUSES
                                        or st.get("verified") in ("unverified", "failed")):
                out.append({**base, **st})
        return out

    out.append({**base, **obj})
    return out


def load_sources(paths, version: str | None = None) -> list[dict]:
    files = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            files.extend(sorted(f for f in path.rglob("*")
                                if f.suffix.lower() in (".jsonl", ".json") and f.is_file()))
        elif path.is_file():
            files.append(path)
    records: list[dict] = []
    for f in files:
        src = str(f).replace("\\", "/")
        try:
            if f.stat().st_size > 50 * 1024 * 1024:
                continue
            if f.suffix.lower() == ".jsonl":
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    for r in _expand_json(obj, src, version):
                        records.append({**r, "_line": i})
            else:
                obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
                for r in _expand_json(obj, src, version):
                    records.append({**r, "_line": 0})
        except Exception:
            continue
    return records


def cluster_failures(records: list[dict], *, top: int = 10, examples: int = 5,
                     version: str | None = None) -> dict:
    counts: Counter = Counter()
    versions: dict[str, Counter] = defaultdict(Counter)
    samples: dict[str, list[dict]] = defaultdict(list)
    for rec in records:
        hit = classify(rec)
        if hit is None:
            continue
        cat, ev = hit
        counts[cat] += 1
        ver = str(rec.get("_version") or version or "unknown")
        versions[cat][ver] += 1
        if len(samples[cat]) < examples:
            samples[cat].append(ev)
    total = sum(counts.values())
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    clusters = [{
        "category": cat, "count": n,
        "share": round(n / total, 4) if total else 0.0,
        "by_version": dict(versions[cat]),
        "examples": samples[cat],
    } for cat, n in ordered[:top]]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "version": version or code_version(),
        "scanned": len(records),
        "failures": total,
        "clusters_total": len(counts),
        "clusters": clusters,
    }


def compare_clusters(current: dict, baseline: dict) -> dict:
    def _by_cat(rep):
        return {c["category"]: sum(c["by_version"].values()) if c.get("by_version") else c["count"]
                for c in rep.get("clusters", [])}
    before, after = _by_cat(baseline), _by_cat(current)
    cats = sorted(set(before) | set(after))
    diff = {c: {"before": before.get(c, 0), "after": after.get(c, 0),
                "delta": after.get(c, 0) - before.get(c, 0)} for c in cats}
    return {
        "baseline_version": baseline.get("version"),
        "current_version": current.get("version"),
        "by_category": diff,
        "new_categories": sorted(c for c in cats if c not in before),
        "resolved_categories": sorted(c for c in cats if c not in after),
        "worsened": sorted(c for c in cats if c in before and c in after and diff[c]["delta"] > 0),
        "improved": sorted(c for c in cats if c in before and c in after and diff[c]["delta"] < 0),
    }


def _print_summary(report: dict, comparison: dict | None = None):
    print("=" * 60)
    print(f"Foxclaw · 离线失败聚类归因 [version={report['version']}]")
    print(f"扫描 {report['scanned']} 条记录 · 失败 {report['failures']} 条 · "
          f"Top {len(report['clusters'])}/{report['clusters_total']} 类")
    print("=" * 60)
    for c in report["clusters"]:
        print(f"  · {c['category']:<22} {c['count']:>4}  {c['share']*100:>5.1f}%  "
              f"by_version={c['by_version']}")
    if comparison:
        print("-" * 60)
        print(f"对比 {comparison['baseline_version']} → {comparison['current_version']}: "
              f"恶化 {len(comparison['worsened'])} 类 {comparison['worsened']} · "
              f"改善 {len(comparison['improved'])} 类 {comparison['improved']}")
        print(f"新增 {comparison['new_categories']} · 消失 {comparison['resolved_categories']}")
    print("=" * 60)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Foxclaw 离线失败聚类归因")
    p.add_argument("paths", nargs="+", help="本地 JSONL/JSON 文件或目录")
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--examples", type=int, default=5)
    p.add_argument("--version", help="版本标签（默认取报告 code_commit 或 git HEAD）")
    p.add_argument("--baseline", help="上一版归因报告 JSON，输出两版对比")
    p.add_argument("--out", help="报告输出路径（默认只打印）")
    args = p.parse_args(argv)

    records = load_sources(args.paths, version=args.version)
    report = cluster_failures(records, top=args.top, examples=args.examples,
                              version=args.version)
    comparison = None
    if args.baseline:
        comparison = compare_clusters(
            report, json.loads(Path(args.baseline).read_text(encoding="utf-8")))
        report["comparison"] = comparison
    _print_summary(report, comparison)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
