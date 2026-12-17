"""Phase 5: 六时钟遥测、白名单净化、JSONL 落盘与 replay/bench 内部工具。"""
import json

import pytest

from foxclaw.desktop.cua_commands import parse_command_line
from foxclaw.desktop.cua_telemetry import (SIX_STAGES, CuaTelemetry, SixClock,
                                          sanitize_record, bench, record_action,
                                          replay, _main)
from foxclaw.skills.cua_stream import cua_stream_act

pytestmark = pytest.mark.anyio


def test_six_clock_marks_and_durations():
    t = {"now": 100.0}
    clock = SixClock(now_fn=lambda: t["now"]).start()
    assert clock.marks_ms() == {s: None for s in SIX_STAGES}
    assert clock.durations_ms() == {s: None for s in SIX_STAGES}
    t["now"] = 100.01
    clock.mark("observation")
    t["now"] = 100.05
    clock.mark("transport")
    t["now"] = 100.20
    clock.mark("inference")
    t["now"] = 100.25
    clock.mark("dispatch")
    t["now"] = 100.30
    clock.mark("app_response")
    t["now"] = 100.40
    clock.mark("feedback")
    marks = clock.marks_ms()
    assert marks["observation"] == 10.0
    assert marks["transport"] == 50.0
    assert marks["inference"] == 200.0
    assert marks["dispatch"] == 250.0
    assert marks["app_response"] == 300.0
    assert marks["feedback"] == 400.0
    dur = clock.durations_ms()
    assert dur["observation"] == 10.0
    assert dur["transport"] == 40.0
    assert dur["inference"] == 150.0
    assert dur["dispatch"] == 50.0
    assert dur["app_response"] == 50.0
    assert dur["feedback"] == 100.0
    with pytest.raises(ValueError):
        clock.mark("unknown")


def test_six_clock_tolerates_skips_and_backwards_marks():
    clock = SixClock(now_fn=lambda: 999.0).start(ts=10.0)
    clock.mark("dispatch", ts=10.05)
    clock.mark("observation", ts=10.02)
    clock.mark("transport", ts=9.0)
    marks = clock.marks_ms()
    assert marks["observation"] == 20.0
    assert marks["transport"] == 0.0
    assert marks["dispatch"] == 50.0
    assert marks["inference"] is None
    dur = clock.durations_ms()
    assert dur["observation"] == 20.0
    assert dur["transport"] == 0.0
    assert dur["inference"] is None
    assert dur["dispatch"] == 30.0


def test_sanitize_record_whitelist_and_redaction():
    rec = sanitize_record({
        "action": "keyboard:type",
        "status": "executed",
        "mode": "background",
        "action_id": "a1",
        "args": {"text": "secret user input"},
        "frame_b64": "aGVsbG8=",
        "frame": "raw png",
        "user_text": "my password is hunter2",
        "prompt": "secret prompt",
        "question": "secret question",
        "unknown": 1,
        "confirmed": "yes",
        "denied": 0,
        "result": "x" * 500,
        "action" + "_extra": "ignored",
    })
    for forbidden in ("args", "frame_b64", "frame", "user_text", "prompt",
                      "question", "unknown", "action_extra"):
        assert forbidden not in rec
    assert rec["action"] == "keyboard:type"
    assert rec["status"] == "executed"
    assert rec["confirmed"] is True
    assert rec["denied"] is False
    assert len(rec["result"]) == 200
    # 控制字符与空白折叠
    clean = sanitize_record({"task_id": " a\nb\tc\x00d ", "error_kind": "\x7fboom"})
    assert clean["task_id"] == "abcd"
    assert clean["error_kind"] == "boom"


def test_sanitize_stage_maps_finite_clamped():
    rec = sanitize_record({
        "marks_ms": {"observation": 1, "transport": "2", "inference": float("nan"),
                     "dispatch": True, "app_response": 3.0},
        "durations_ms": {"observation": 1.23456, "feedback": float("inf")},
    })
    assert rec["marks_ms"]["observation"] == 1.0
    assert rec["marks_ms"]["transport"] is None
    assert rec["marks_ms"]["inference"] is None
    assert rec["marks_ms"]["dispatch"] is None
    assert rec["marks_ms"]["feedback"] is None
    assert rec["durations_ms"]["observation"] == 1.235
    assert rec["durations_ms"]["feedback"] is None


def test_telemetry_ring_bounded_and_jsonl_sanitized(tmp_path):
    path = tmp_path / "logs" / "cua.jsonl"
    tel = CuaTelemetry(path, max_records=2)
    for i in range(4):
        tel.record({"action_id": f"a{i}", "action": "click",
                    "args": {"x": i}, "frame_b64": "raw", "status": "executed"})
    kept = tel.records()
    assert [r["action_id"] for r in kept] == ["a2", "a3"]
    assert all("args" not in r and "frame_b64" not in r for r in kept)
    # records() 返回副本
    kept[0]["action"] = "mutated"
    assert tel.records()[0]["action"] == "click"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    for line in lines:
        obj = json.loads(line)
        assert "args" not in obj and "frame_b64" not in obj
    assert [json.loads(line)["action_id"] for line in lines] == ["a0", "a1", "a2", "a3"]


def test_telemetry_write_failure_observable_not_raising(tmp_path):
    target = tmp_path / "is_a_dir"
    target.mkdir()
    tel = CuaTelemetry(target)
    rec = tel.record({"action": "click", "status": "blocked"})
    assert rec["action"] == "click"
    assert tel.last_write_error
    assert len(tel.records()) == 1


def test_record_action_with_clock_and_none_telemetry():
    t = {"now": 5.0}
    tel = CuaTelemetry(now_fn=lambda: t["now"])
    clock = tel.clock().start()
    t["now"] = 5.01
    clock.mark("observation")
    t["now"] = 5.04
    clock.mark("dispatch")
    rec = record_action(tel, clock, action="mouse:click", action_id="a1",
                        mode="background", status="executed", confirmed=False,
                        frame_sha256="abc", result="ok " + "y" * 300)
    assert rec["marks_ms"]["observation"] == 10.0
    assert rec["durations_ms"]["dispatch"] == 30.0
    assert rec["action"] == "mouse:click"
    assert len(rec["result"]) == 200
    assert record_action(tel, clock, action="wait")["action"] == "wait"
    assert record_action(None, clock, action="x") is None
    assert tel.records()[-1]["status"] == ""


def test_replay_jsonl_and_resilient_loading(tmp_path):
    path = tmp_path / "tele.jsonl"
    tel = CuaTelemetry(path, now_fn=lambda: 1.0)
    clock = SixClock(now_fn=lambda: 2.0).start()
    clock.mark("observation")
    clock.mark("feedback")
    record_action(tel, clock, action="click", action_id="a1", mode="drive",
                  status="executed", task_id="t1", denied=False)
    record_action(tel, clock, action="type", action_id="a2", mode="drive",
                  status="blocked", denied=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("\nnot-json\n[1,2]\n")
        f.write(json.dumps({"action_id": "a3", "args": {"secret": "x"}}) + "\n")
    out = replay(path)
    assert out["count"] == 3
    tl = out["timeline"]
    assert [r["action_id"] for r in tl] == ["a1", "a2", "a3"]
    assert tl[0]["marks_ms"]["observation"] == 0.0
    assert tl[0]["marks_ms"]["feedback"] == 0.0
    assert tl[0]["total_ms"] == 0.0
    assert tl[1]["denied"] is True
    assert "args" not in json.dumps(tl[2])
    assert replay(tmp_path / "missing.jsonl") == {"count": 0, "timeline": []}
    # dict/list 输入也支持
    assert replay({"action_id": "x", "status": "executed"})["count"] == 1
    assert replay([{"action_id": "x"}, "bad", {"action_id": "y"}])["count"] == 2


def test_bench_p50_p95_success_rate():
    records = []
    durations = [10, 20, 30, 40]
    statuses = ["executed", "executed", "blocked", "execution_failed"]
    for i, (d, st) in enumerate(zip(durations, statuses)):
        records.append({
            "action_id": f"a{i}", "status": st, "denied": False,
            "marks_ms": {s: float(d) for s in SIX_STAGES},
            "durations_ms": {"observation": d, "transport": d * 2,
                             "inference": None, "dispatch": d, "app_response": d,
                             "feedback": d},
        })
    records.append({"action_id": "a4", "status": "executed", "denied": True,
                    "marks_ms": {"observation": 5}, "durations_ms": {"observation": 5}})
    out = bench(records)
    assert out["count"] == 5
    assert out["success"] == 2
    assert out["success_rate"] == 0.4
    obs = out["stages_ms"]["observation"]
    assert obs["count"] == 5
    assert obs["p50"] == 20.0
    assert obs["p95"] == 40.0
    inf = out["stages_ms"]["inference"]
    assert inf == {"count": 0, "p50": None, "p95": None}
    assert out["total_ms"] == {"count": 5, "p50": 20.0, "p95": 40.0}
    assert bench([])["success_rate"] is None
    assert bench([])["total_ms"]["p50"] is None
    assert bench(records, stages=("observation",))["stages_ms"].keys() == {"observation"}


def test_telemetry_cli_replay_and_bench(tmp_path, capsys):
    path = tmp_path / "t.jsonl"
    tel = CuaTelemetry(path, now_fn=lambda: 1.0)
    clock = tel.clock().start()
    clock.mark("inference")
    record_action(tel, clock, action="click", action_id="a1", status="executed")
    assert _main(["replay", str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1 and out["timeline"][0]["action_id"] == "a1"
    assert _main(["bench", str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["success"] == 1 and out["stages_ms"]["inference"]["p50"] == 0.0


async def test_stream_loop_results_feed_telemetry_end_to_end(tmp_path):
    path = tmp_path / "e2e.jsonl"
    tel = CuaTelemetry(path)
    calls = []

    async def fake_act(action, args, **kwargs):
        calls.append((action, args))
        return {"ok": True, "executed": True}

    cmds = [parse_command_line(line, line_no=i + 1)
            for i, line in enumerate(['click 10 20', 'type "hello"', 'done'])]
    result = await cua_stream_act(fake_act, cmds)
    assert result["status"] == "done_candidate" and result["ok"] is True
    assert [c[0] for c in calls] == ["mouse:click", "keyboard:type"]

    c0 = tel.clock().start()
    c0.mark("observation")
    c0.mark("dispatch")
    c0.mark("feedback")
    record_action(tel, c0, action="mouse:click", action_id="a1", mode="background",
                  status="executed", result="executed")
    c1 = tel.clock().start()
    c1.mark("inference")
    c1.mark("dispatch")
    record_action(tel, c1, action="keyboard:type", action_id="a2", mode="background",
                  status="execution_failed", error_kind="failed")
    summary = bench(path)
    assert summary["count"] == 2 and summary["success"] == 1
    assert summary["success_rate"] == 0.5
    assert replay(path)["timeline"][1]["action"] == "keyboard:type"
