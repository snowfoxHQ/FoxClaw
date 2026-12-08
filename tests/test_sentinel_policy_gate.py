"""P1-02-1: PolicyGate 与真实 SentinelClient 的参数契约集成测试。

Guardian 开启时 PolicyGate 的 action_evaluator 是 SentinelClient.evaluate;
关闭时是 skills.permission.evaluate。两条路径必须给出同一套授权语义:
pre_approved 仅影响 Stage 4,destructive/deny/taint 门槛不放宽,tier 不丢失。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ["FOXCLAW_EMBEDDING_MODEL"] = "foxclaw-nonexistent-fast"
sys.path.insert(0, str(Path(__file__).parent.parent))

from foxclaw import Foxclaw
from foxclaw.kernel import PolicyGate
from foxclaw.kernel.sentinel_client import SentinelClient
from foxclaw.skills import SkillSpec
from foxclaw.skills.permission import (
    DESTRUCTIVE_CONFIRM,
    ORIGIN_APPROVED,
    SIDE_EFFECT_CONFIRM,
    TIER_EXPLICIT,
    TIER_PROHIBITED,
    PermissionRules,
    evaluate as permission_evaluate,
)


@contextmanager
def _foxclaw(guardian: bool, data_dir: str):
    keys = ("FOXCLAW_GUARDIAN", "FOXCLAW_GUARDIAN_DATA_DIR")
    previous = {k: os.environ.get(k) for k in keys}
    if guardian:
        os.environ["FOXCLAW_GUARDIAN"] = "1"
    else:
        os.environ.pop("FOXCLAW_GUARDIAN", None)
    os.environ["FOXCLAW_GUARDIAN_DATA_DIR"] = data_dir
    os_ = Foxclaw(data_dir=data_dir, shadow_rounds=5)
    try:
        yield os_
    finally:
        if getattr(os_, "sentinel", None) is not None:
            os_.sentinel.close()
        asyncio.run(os_.aclose())
        for k, v in previous.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _skill(sid: str, **kw) -> SkillSpec:
    return SkillSpec(id=sid, name=sid, description=sid, side_effect="write", **kw)


def _assert_policy_semantics(gate: PolicyGate) -> None:
    write = _skill("p1021_write")

    v = gate.check_action(write, {}, confirmed=False)
    assert v.level == "confirm" and v.tier == TIER_EXPLICIT
    assert v.raw.reason_code == SIDE_EFFECT_CONFIRM
    assert v.decision_id

    v = gate.check_action(write, {}, confirmed=False, pre_approved=True)
    assert v.level == "allow" and v.raw.reason_code == ORIGIN_APPROVED
    assert v.tier == TIER_EXPLICIT

    destructive = _skill("p1021_delete", destructive=True)
    v = gate.check_action(destructive, {}, confirmed=False, pre_approved=True)
    assert v.level == "confirm" and v.raw.reason_code == DESTRUCTIVE_CONFIRM

    forbidden = _skill("p1021_forbidden")
    v = gate.check_action(
        forbidden, {}, rules=PermissionRules(deny=["p1021_forbidden"]),
        confirmed=True, pre_approved=True,
    )
    assert v.level == "deny" and v.tier == TIER_PROHIBITED


def test_guardian_on_policy_gate_with_real_sentinel_client():
    """Guardian 开启:真实跨进程 evaluate 必须接受 pre_approved 并回传 tier。"""
    d = tempfile.mkdtemp(prefix="pg_sentinel_on_")
    try:
        with _foxclaw(True, d) as os_:
            assert os_.sentinel is not None
            assert getattr(os_.policy_gate._eval, "__self__", None) is os_.sentinel
            _assert_policy_semantics(os_.policy_gate)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_guardian_off_policy_gate_same_semantics():
    """Guardian 关闭:进程内 evaluate 与 Sentinel 路径语义逐项一致。"""
    d = tempfile.mkdtemp(prefix="pg_sentinel_off_")
    try:
        with _foxclaw(False, d) as os_:
            assert os_.sentinel is None
            assert os_.policy_gate._eval is permission_evaluate
            _assert_policy_semantics(os_.policy_gate)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_sentinel_unavailable_stays_fail_closed_with_pre_approved():
    """守门人不可达时,pre_approved 也不能把 fail-closed 变成放行。"""
    dead = SentinelClient.__new__(SentinelClient)
    dead._lock = threading.Lock()
    dead._req_id = 0
    dead._proc = None
    gate = PolicyGate(action_evaluator=dead.evaluate)
    v = gate.check_action(_skill("p1021_dead"), {}, confirmed=True, pre_approved=True)
    assert v.level == "deny"
    assert v.raw.reason_code == "SENTINEL_UNAVAILABLE"


def main():
    test_guardian_on_policy_gate_with_real_sentinel_client()
    test_guardian_off_policy_gate_same_semantics()
    test_sentinel_unavailable_stays_fail_closed_with_pre_approved()
    print("✓ P1-02-1: Guardian 开/关授权语义一致,pre_approved 不扩大范围")


if __name__ == "__main__":
    main()
