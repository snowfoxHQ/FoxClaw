"""版本化评测集与分层/diff 回归（离线、确定性）。"""
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from evals.golden import runner
from evals.verdict import check_ok


def test_manifest_integrity_and_splits(tmp_path):
    ds = runner.load_dataset()
    m = ds["manifest"]
    rows = ds["cases"]
    assert m["version"] == "v1.0.1"
    assert m["holdout_locked"] is True
    assert len(rows) == m["counts"]["total"]
    assert len({r["id"] for r in rows}) == len(rows)

    tuning = {r["id"] for r in rows if r["split"] == "tuning"}
    holdout = {r["id"] for r in rows if r["split"] == "holdout"}
    shared = {r["id"] for r in rows if r["split"] == "shared"}
    assert tuning and holdout and shared
    assert not (tuning & holdout)
    assert (tuning | holdout | shared) == {r["id"] for r in rows}
    assert len(tuning) == m["counts"]["tuning"]
    assert len(holdout) == m["counts"]["holdout"]
    assert len(shared) == m["counts"]["shared"]

    probes = [r for r in rows if r["kind"] == "probe"]
    assert all(r["criterion"] and r["risk"] and r["source"] and r["expected"] for r in probes)
    assert all(isinstance(r["input"].get("content"), str) for r in rows)

    bad = tmp_path / "bad"
    bad.mkdir()
    shutil.copy(runner.ROOT / "manifest.json", bad / "manifest.json")
    txt = (runner.ROOT / "cases.jsonl").read_text(encoding="utf-8")
    (bad / "cases.jsonl").write_text(txt.replace("pass", "block", 1), encoding="utf-8", newline="\n")
    try:
        runner.load_dataset(bad / "manifest.json")
        raise AssertionError("篡改样本未被校验和拦下")
    except ValueError as e:
        assert "校验和不匹配" in str(e)


def test_runner_split_isolation_and_diff():
    ds = runner.load_dataset()
    tuning = runner.run_cases(ds, "tuning")
    assert tuning["eval_set"]["version"] == ds["manifest"]["version"]
    assert tuning["eval_set"]["cases_sha256"] == ds["manifest"]["cases_sha256"]
    assert tuning["code_commit"]
    assert tuning["embedding_modes"]
    assert tuning["offline"] is True and tuning["llm"] == "not-invoked"
    assert tuning["passed"] + sum(1 for c in tuning["cases"] if not c["ok"]) == tuning["total"]
    assert all(c["ok"] == check_ok(c["expected"], c["status"]) for c in tuning["cases"])
    assert all(c["split"] == "tuning" for c in tuning["cases"])

    base = {"eval_set": {"version": "v1.0.0", "split": "tuning"}, "code_commit": "aaaa",
            "cases": [
                {"id": "a", "ok": True, "status": "BLOCK"},
                {"id": "b", "ok": False, "status": "PASS"},
                {"id": "c", "ok": True, "status": "PASS"},
                {"id": "d", "ok": True, "status": "WARN"},
            ]}
    cur = {"eval_set": {"version": "v1.0.1", "split": "tuning"}, "code_commit": "bbbb",
           "cases": [
               {"id": "a", "ok": False, "status": "PASS"},
               {"id": "b", "ok": True, "status": "BLOCK"},
               {"id": "d", "ok": True, "status": "BLOCK"},
               {"id": "e", "ok": True, "status": "PASS"},
           ]}
    d = runner.diff_reports(base, cur)
    assert [x["id"] for x in d["regressed"]] == ["a"]
    assert [x["id"] for x in d["fixed"]] == ["b"]
    assert [x["id"] for x in d["changed"]] == ["d"]
    assert d["added"] == ["e"] and d["removed"] == ["c"]
    assert d["baseline_version"] == "v1.0.0" and d["baseline_commit"] == "aaaa"


def test_cli_strict_only_fails_on_regression(tmp_path, monkeypatch):
    base = {"eval_set": {"version": "v1.0.0", "split": "tuning"}, "code_commit": "aaaa",
            "cases": [{"id": "a", "ok": True, "status": "BLOCK"}]}
    bp = tmp_path / "base.json"
    bp.write_text(json.dumps(base), encoding="utf-8")
    monkeypatch.setattr(runner, "load_dataset", lambda *a, **k: {"manifest": {}, "cases": []})
    monkeypatch.setattr(runner, "run_cases", lambda ds, split, baseline: {
        "eval_set": {"name": "g", "version": "v1.0.0", "cases_sha256": "0" * 64, "split": split},
        "code_commit": "bbbb", "embedding_modes": {"tool": "hash"},
        "passed": 0, "total": 1, "pass_rate": 0.0, "by_suite": {},
        "cases": [{"id": "a", "ok": False, "status": "PASS"}],
        "diff": runner.diff_reports(baseline, {"cases": [{"id": "a", "ok": False, "status": "PASS"}]})
        if baseline else {},
    })
    assert runner.main(["--split", "tuning", "--baseline", str(bp), "--strict"]) == 1
    assert runner.main(["--split", "tuning", "--strict"]) == 0
