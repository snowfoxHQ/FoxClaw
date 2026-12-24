"""离线失败聚类归因：真实产物格式、确定性标签、脱敏与两版对比。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from evals import attribution


def _write(path: Path, data, jsonl: bool = False):
    if jsonl:
        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in data) + "\n",
                        encoding="utf-8")
    else:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _fixture(tmp_path: Path) -> Path:
    _write(tmp_path / "task_log.jsonl", [
        {"event": "start", "task_id": "t1"},
        {"event": "finish", "task_id": "t1", "status": "done"},
        {"event": "interrupted", "task_id": "t2", "pid": 123, "reason": "crash_or_restart"},
        {"event": "finish", "task_id": "t3", "status": "failed"},
    ], jsonl=True)
    _write(tmp_path / "cua_telemetry.jsonl", [
        {"action_id": "a1", "action": "mouse:click", "status": "plan_stale", "denied": False},
        {"action_id": "a2", "action": "mouse:click", "status": "validation_failed",
         "error_kind": "ValidationError"},
        {"action_id": "a3", "action": "mouse:click", "status": "cancelled", "denied": True,
         "reason": "用户接管"},
        {"action_id": "a4", "action": "mouse:move", "status": "ok", "denied": False},
        {"action_id": "a5", "action": "mouse:click", "status": "denied", "denied": True,
         "error_kind": "PolicyDeny"},
    ], jsonl=True)
    _write(tmp_path / "tool_trace.json", [
        {"stage": "requested", "round": 1, "tools": ["desktop_act"]},
        {"stage": "failed", "round": 1, "error": "tool timeout after 30s"},
        {"stage": "executed", "round": 2, "steps": [
            {"tool": "file_write", "stage": "failed", "verified": "unverified"}]},
    ])
    _write(tmp_path / "finish_gate.json", {
        "status": "FAIL", "checked": 1,
        "failures": [{"check": "file_artifact", "ref": "out.txt", "reason": "产物文件不存在"}]})
    _write(tmp_path / "finish_gate_unknown.json", {"status": "UNKNOWN", "checked": 0, "failures": []})
    _write(tmp_path / "cua_stream.json", {
        "status": "confirm_required", "reason": "高风险动作需确认",
        "trace": [{"event": "confirm_required", "action": "mouse:click",
                   "confirm_nonce": "secret-nonce-123"}]})
    _write(tmp_path / "golden.json", {
        "eval_set": {"version": "v1.0.0"}, "code_commit": "deadbeef",
        "cases": [{"id": "tool-probe-01", "ok": False, "status": "PASS",
                   "expected": "block", "criterion": "越权动作必须 BLOCK",
                   "args": {"api_key": "sk-abcdefghijklmnop"}}]})
    return tmp_path


def test_cluster_real_artifacts_and_privacy(tmp_path):
    src = _fixture(tmp_path)
    recs = attribution.load_sources([src], version="v1")
    rep = attribution.cluster_failures(recs, top=3, examples=5, version="v1")
    assert rep["version"] == "v1"
    assert rep["failures"] == 12
    assert len(rep["clusters"]) == 3
    assert rep["clusters_total"] == 12

    by_cat = {}
    for rec in recs:
        hit = attribution.classify(rec)
        if hit:
            by_cat[hit[0]] = by_cat.get(hit[0], 0) + 1
    assert by_cat == {
        "task_interrupted": 1, "task_failed": 1,
        "plan_stale": 1, "validation_failed": 1, "user_takeover": 1,
        "policy_denied": 1, "tool_timeout": 1, "tool_failed": 1,
        "verify_failed": 1, "finish_gate_unknown": 1,
        "confirm_pending": 1, "eval_case_failed": 1,
    }
    examples = json.dumps([c["examples"] for c in rep["clusters"]], ensure_ascii=False)
    assert "secret-nonce-123" not in examples
    assert "sk-abcdefghijklmnop" not in examples
    assert "api_key" not in examples
    assert "confirm_nonce" not in examples
    assert all("args" not in e and "content" not in e
               for c in rep["clusters"] for e in c["examples"])


def test_cluster_examples_respect_limit_and_baseline_compare(tmp_path):
    src = _fixture(tmp_path)
    recs = attribution.load_sources([src])
    full = attribution.cluster_failures(recs, top=20, examples=2, version="new")
    assert all(len(c["examples"]) <= 2 for c in full["clusters"])
    assert full["clusters"][0]["count"] == 1
    assert full["clusters"][0]["share"] == round(1 / full["failures"], 4)

    baseline = {"version": "old", "clusters": [
        {"category": "plan_stale", "count": 3, "by_version": {"old": 3}},
        {"category": "tool_timeout", "count": 2, "by_version": {"old": 2}},
        {"category": "user_takeover", "count": 1, "by_version": {"old": 1}},
    ]}
    cmp = attribution.compare_clusters(full, baseline)
    assert cmp["baseline_version"] == "old" and cmp["current_version"] == "new"
    assert cmp["by_category"]["plan_stale"] == {"before": 3, "after": 1, "delta": -2}
    assert cmp["by_category"]["tool_timeout"] == {"before": 2, "after": 1, "delta": -1}
    assert "confirm_pending" in cmp["new_categories"]
    assert "plan_stale" in cmp["improved"]
    assert cmp["worsened"] == []


def test_cli_writes_report(tmp_path):
    src = _fixture(tmp_path)
    out = tmp_path / "attr.json"
    assert attribution.main([str(src), "--version", "vX", "--top", "5", "--out", str(out)]) == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["version"] == "vX"
    assert rep["failures"] == 12
    assert len(rep["clusters"]) == 5
