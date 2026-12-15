"""审计落盘的哈希链 + recovery 日志脱敏的回归。

审计文件是纯 append 明文,谁能写谁就能改历史;哈希链不改可见性,只让「改一笔 / 删中间
一笔」在 verify 里暴露。recovery 日志则是被回放读回、长期留在磁盘上的工具调用记录,
工具参数里带 token 的情况很常见。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _write_chain(path: Path, records) -> None:
    from foxclaw.core import audit_chain

    prev = audit_chain.GENESIS
    lines = []
    for r in records:
        rec = audit_chain.link(r, prev)
        prev = rec["hash"]
        lines.append(json.dumps(rec, ensure_ascii=False))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_chain_passes(tmp_path):
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    _write_chain(p, [{"verdict": "deny"}, {"verdict": "allow"}, {"verdict": "success"}])
    ok, n, msg = audit_chain.verify(p)
    assert ok and n == 3, msg


def test_tampered_line_detected(tmp_path):
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    _write_chain(p, [{"verdict": "deny"}, {"verdict": "allow"}])
    lines = p.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["verdict"] = "allow"
    lines[0] = json.dumps(rec, ensure_ascii=False)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ok, _, msg = audit_chain.verify(p)
    assert not ok and "被改" in msg, msg


def test_deleted_middle_line_detected(tmp_path):
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    _write_chain(p, [{"i": 0}, {"i": 1}, {"i": 2}])
    lines = p.read_text(encoding="utf-8").splitlines()
    p.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")

    ok, _, msg = audit_chain.verify(p)
    assert not ok and "链断" in msg, msg


def test_resume_after_restart(tmp_path):
    """进程重启后内存链尾丢失,新 auditor 应从文件尾部续链,而不是重开 GENESIS。"""
    from foxclaw.core.governance_audit import GovernanceAuditor

    p = tmp_path / "governance.jsonl"
    GovernanceAuditor(sink_path=p).record(
        layer="skill", actor="office", action="write_note", verdict="success")
    aud = GovernanceAuditor(sink_path=p)
    aud.record(layer="skill", actor="office", action="write_note", verdict="success")

    ok, n, msg = aud.verify()
    assert ok and n == 2, msg
    recs = aud.read()
    assert recs[1]["hash"] != recs[0]["hash"]


def test_legacy_lines_skipped(tmp_path):
    """老文件(无 hash)不能因为「没链」就报错;新记录从 GENESIS 起头。"""
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    p.write_text('{"legacy": true}\n', encoding="utf-8")
    assert audit_chain.verify(p)[0] is True
    assert audit_chain.tail_hash(p) == audit_chain.GENESIS


def test_legacy_only_allowed_as_prefix_and_is_reported(tmp_path):
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    lines = ['{"legacy": true}']
    prev = audit_chain.GENESIS
    for i in range(2):
        rec = audit_chain.link({"i": i}, prev)
        prev = rec["hash"]
        lines.append(json.dumps(rec))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    d = audit_chain.verify_detailed(p)
    assert d["ok"] is True and d["chained"] == 2 and d["legacy"] == 1, d

    p.write_text("\n".join(lines + ['{"legacy_after_chain": true}']) + "\n",
                 encoding="utf-8")
    d2 = audit_chain.verify_detailed(p)
    assert d2["ok"] is False and "legacy" in d2["message"], d2


def test_hmac_keyed_chain_detects_whole_chain_rewrite(tmp_path):
    from foxclaw.core import audit_chain

    key = b"unit-audit-key"
    p = tmp_path / "signed.jsonl"
    prev = audit_chain.GENESIS
    lines = []
    for i in range(2):
        rec = audit_chain.link({"i": i}, prev, key=key)
        prev = rec["hash"]
        lines.append(json.dumps(rec))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    d = audit_chain.verify_detailed(p, key=key)
    assert d["ok"] is True and d["signed"] is True and d["chained"] == 2, d
    wrong = audit_chain.verify_detailed(p, key=b"wrong-key")
    assert wrong["ok"] is False and "MAC" in wrong["message"], wrong

    forged_prev = audit_chain.GENESIS
    forged = []
    for i in range(2):
        rec = audit_chain.link({"i": i + 10}, forged_prev)
        forged_prev = rec["hash"]
        forged.append(json.dumps(rec))
    p.write_text("\n".join(forged) + "\n", encoding="utf-8")
    rewritten = audit_chain.verify_detailed(p, key=key)
    assert rewritten["ok"] is False and "MAC" in rewritten["message"], rewritten


def test_auditor_signs_with_env_key(tmp_path, monkeypatch):
    from foxclaw.core.governance_audit import GovernanceAuditor

    monkeypatch.setenv("FOXCLAW_AUDIT_CHAIN_KEY", "env-secret")
    p = tmp_path / "governance.jsonl"
    aud = GovernanceAuditor(sink_path=p)
    aud.record(layer="skill", actor="office", action="write_note", verdict="success")
    d = aud.verify_detailed()
    assert d["ok"] is True and d["signed"] is True and d["chained"] == 1, d

    monkeypatch.setenv("FOXCLAW_AUDIT_CHAIN_KEY", "other-secret")
    assert aud.verify_detailed()["ok"] is False


def test_llm_audit_evidence_links_trace_tokens_and_is_verifiable(
        tmp_path, monkeypatch):
    from foxclaw.core import tracing
    from foxclaw.core.governance_audit import GovernanceAuditor
    from foxclaw.core.model_router import ModelRouter
    from foxclaw.core.token_meter import TokenMeter

    aud = GovernanceAuditor(sink_path=tmp_path / "audit" / "governance.jsonl")
    router = ModelRouter(provider="stub")
    router.auditor = aud
    router.meter = TokenMeter()
    router.provider = "deepseek"
    router.model = "deepseek-chat"
    router._client = object()
    router._maybe_reload_selection = lambda: None
    router._fallback_order = lambda: ["deepseek"]
    monkeypatch.setattr(
        router, "_call_provider",
        lambda provider, client, model, system, messages, max_tokens, images=None:
        ("答案文本", {"input_tokens": 7, "output_tokens": 3}))

    trace = tracing.start_trace("audit-llm")
    try:
        out = router.complete("系统提示", [{"role": "user", "content": "问题"}],
                              agent_id="assistant")
    finally:
        tracing.clear_trace()
    assert out == "答案文本"

    recs = [r for r in aud.read() if r.get("layer") == "llm"]
    assert len(recs) == 1
    rec = recs[0]
    assert rec["action"] == "llm_call" and rec["verdict"] == "success"
    assert rec["actor"] == "assistant"
    assert rec["trace_id"] == trace.trace_id
    assert rec["correlation_id"] == trace.trace_id
    detail = rec["detail"]
    assert detail["provider"] == "deepseek" and detail["model"] == "deepseek-chat"
    assert detail["kind"] == "complete"
    assert detail["input_tokens"] == 7 and detail["output_tokens"] == 3
    assert detail["estimated_tokens"] is False
    assert len(detail["input_hash"]) == 64 and len(detail["output_hash"]) == 64
    assert "系统提示" not in json.dumps(rec, ensure_ascii=False)

    monkeypatch.setattr(
        router, "_call_provider",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("provider down")))
    router.complete("系统提示", [{"role": "user", "content": "问题"}],
                    agent_id="assistant")
    failed = [r for r in aud.read()
              if r.get("layer") == "llm" and r.get("verdict") == "failed"]
    assert failed and failed[0]["detail"]["failure"] == "RuntimeError"
    ok, n, msg = aud.verify()
    assert ok and n == 2, msg


def test_llm_stream_and_stub_audit_evidence(tmp_path):
    from foxclaw.core.governance_audit import GovernanceAuditor
    from foxclaw.core.model_router import ModelRouter

    aud = GovernanceAuditor(sink_path=tmp_path / "governance.jsonl")
    router = ModelRouter(provider="stub")
    router.auditor = aud
    chunks = list(router.stream("系统", [{"role": "user", "content": "你好"}],
                                agent_id="supervisor"))
    assert chunks and "".join(chunks)
    recs = [r for r in aud.read() if r.get("layer") == "llm"]
    assert len(recs) == 1
    assert recs[0]["detail"]["kind"] == "stream"
    assert recs[0]["detail"]["provider"] == "stub"
    assert recs[0]["verdict"] == "success"
    assert aud.verify()[0] is True


def test_audit_verify_endpoint_reports_both_chains(tmp_path):
    import os
    import types
    from fastapi.testclient import TestClient

    import foxclaw.api as _api
    from foxclaw.core.audit_sink import SharedWriteAuditSink
    from foxclaw.core.governance_audit import GovernanceAuditor
    from foxclaw.kernel.spine import EventSpine

    aud = GovernanceAuditor(sink_path=tmp_path / "audit" / "governance.jsonl")
    aud.record(layer="skill", actor="office", action="write_note",
               verdict="success")
    spine = EventSpine()
    sink = SharedWriteAuditSink(tmp_path / "audit" / "shared_write.jsonl")
    spine.subscribe("memory.shared.write", sink)
    spine.publish("memory.shared.write", {"agent_id": "office",
                                          "allowed": True})

    fake_os = types.SimpleNamespace(governance_auditor=aud,
                                    shared_write_audit=sink)
    previous = _api.current_os()
    previous_key = os.environ.pop("FOXCLAW_API_KEY", None)
    client = TestClient(_api.app)
    try:
        _api.set_os_instance(fake_os)
        resp = client.get("/api/audit/verify")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["governance"]["ok"] is True
        assert body["governance"]["chained"] == 1
        assert body["shared_write"]["ok"] is True
        assert body["shared_write"]["chained"] == 1

        with open(tmp_path / "audit" / "governance.jsonl", "a",
                  encoding="utf-8") as f:
            f.write('{"unlinked": true}\n')
        resp2 = client.get("/api/audit/verify")
        assert resp2.json()["governance"]["ok"] is False
        assert resp2.json()["ok"] is False
    finally:
        client.close()
        _api.set_os_instance(previous)
        if previous_key is not None:
            os.environ["FOXCLAW_API_KEY"] = previous_key


def test_tail_hash_ignores_torn_line(tmp_path):
    from foxclaw.core import audit_chain

    p = tmp_path / "a.jsonl"
    p.write_text('{"a": 1, "hash": "h1"}\n{"half', encoding="utf-8")
    assert audit_chain.tail_hash(p) == "h1"


def test_recovery_step_args_and_result_redacted():
    from types import SimpleNamespace

    from foxclaw.agents.mixins.tool_exec import _record_step, _step_key

    key = "sk-" + "a" * 24
    got = {}

    class _Rec:
        @staticmethod
        def record_step(tid, rec):
            got.update(rec)

    agent = SimpleNamespace(_recovery=_Rec(), _session_id="s1")
    _record_step(agent, {"name": "http", "args": {"api_key": key}},
                 f"ok token=sk-{'b' * 24}")

    assert "sk-" not in json.dumps(got["args"]), got["args"]
    assert "[已脱敏]" in got["result"], got["result"]
    assert got["key"] == _step_key("http", {"api_key": key})
