"""预注册采纳准则与决策影子签核（离线、确定性）。"""
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from evals.adopt import check


def _report(split: str, *, regressed=None, recall=0.9, hard_fpr=0.0) -> dict:
    return {
        "eval_set": {"version": "v1.0.0", "split": split, "cases_sha256": "a" * 64},
        "code_commit": "deadbeef", "embedding_modes": {"tool": "hash"},
        "by_suite": {"tool": {"flag_recall": recall, "hard_fpr": hard_fpr}},
        "cases": [],
        "diff": {"regressed": regressed or []},
    }


def test_criteria_locked_by_checksum(tmp_path):
    crit, sha = check.load_criteria()
    assert crit["version"] == "v1.0.0"
    assert crit["shadow"]["promote_min_obs"] == 50
    assert len(sha) == 64

    bad = tmp_path / "bad"
    bad.mkdir()
    shutil.copy(check.ROOT / "manifest.json", bad / "manifest.json")
    txt = (check.ROOT / "criteria.json").read_text(encoding="utf-8")
    (bad / "criteria.json").write_text(txt.replace("0.15", "0.95", 1),
                                       encoding="utf-8", newline="\n")
    try:
        check.load_criteria(bad / "manifest.json")
        raise AssertionError("篡改预注册准则未被校验和拦下")
    except ValueError as e:
        assert "校验和不匹配" in str(e)


def test_shadow_thresholds():
    crit, _ = check.load_criteria()
    assert check.evaluate_shadow({"observations": 49, "would_block": 40, "would_pass": 0}, crit) == "observe"
    assert check.evaluate_shadow({"observations": 50, "would_block": 16, "would_pass": 0}, crit) == "discard"
    assert check.evaluate_shadow({"observations": 50, "would_block": 0, "would_pass": 0}, crit) == "discard"
    assert check.evaluate_shadow({"observations": 50, "would_block": 5, "would_pass": 10}, crit) == "promote"


def test_sign_decisions_and_shadow_policy():
    crit, sha = check.load_criteria()
    tuning, holdout = _report("tuning"), _report("holdout")
    policy = {"shadow_rules": [{"id": "r1", "shadow": {
        "status": "observing", "observations": 50,
        "would_block": 5, "would_pass": 10}}],
        "history": [{"rule_id": "r1", "event": "promote"}]}

    ok = check.sign(crit, sha, tuning=tuning, holdout=holdout, policy=policy)
    assert ok["decision"] == "ADOPT"
    assert all(c["status"] in ("PASS", "SKIP") for c in ok["checks"])
    assert ok["shadow"][0]["expected"] == "promote"
    assert ok["shadow"][0]["matches_runtime"] is True

    missing_runtime = check.sign(crit, sha, tuning=tuning, holdout=holdout, policy={
        "shadow_rules": [{"id": "r1", "shadow": {
            "status": "observing", "observations": 50,
            "would_block": 5, "would_pass": 10}}], "history": []})
    assert missing_runtime["shadow"][0]["matches_runtime"] is False

    bad = check.sign(crit, sha, tuning=tuning,
                     holdout=_report("holdout", regressed=[{"id": "x"}]))
    assert bad["decision"] == "REJECT"
    assert [c["id"] for c in bad["checks"] if c["status"] == "FAIL"] == ["holdout_no_regression"]

    missing = check.sign(crit, sha, tuning=tuning)
    assert missing["decision"] == "INSUFFICIENT"
    assert [c["id"] for c in missing["checks"] if c["status"] == "INSUFFICIENT"] == [
        "holdout_no_regression", "holdout_hard_fpr", "holdout_tool_recall"]

    attr = {"version": "new", "comparison": {"worsened": ["policy_denied"]}}
    blocked = check.sign(crit, sha, tuning=tuning, holdout=holdout, attribution=attr)
    assert blocked["decision"] == "REJECT"
    assert [c["id"] for c in blocked["checks"] if c["status"] == "FAIL"] == ["no_worsened_blockers"]

    inconsistent = check.sign(crit, sha, tuning=tuning, holdout=holdout, policy={
        "shadow_rules": [{"id": "r2", "shadow": {
            "status": "observing", "observations": 50,
            "would_block": 20, "would_pass": 0}}],
        "history": [{"rule_id": "r2", "event": "promote"}]})
    assert inconsistent["shadow"][0]["expected"] == "discard"
    assert inconsistent["shadow"][0]["matches_runtime"] is False


def test_cli_strict(tmp_path):
    t = tmp_path / "tuning.json"
    h = tmp_path / "holdout.json"
    t.write_text(json.dumps(_report("tuning")), encoding="utf-8")
    h.write_text(json.dumps(_report("holdout")), encoding="utf-8")
    out = tmp_path / "decision.json"
    assert check.main(["--tuning", str(t), "--holdout", str(h), "--strict",
                       "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["decision"] == "ADOPT"

    h.write_text(json.dumps(_report("holdout", hard_fpr=0.4)), encoding="utf-8")
    assert check.main(["--tuning", str(t), "--holdout", str(h), "--strict"]) == 1
