"""
统一事件脊柱(EventSpine, 第二项)测试 —— 全离线。

覆盖:
 1. EventSpine:发布/订阅(前缀匹配) + 投影(收到每条) + 有界历史
 2. SystemBus 门面:退化为脊柱门面后,既有消费者零改;系统事件汇入脊柱
 3. Harness → 脊柱转发:harness 事件汇入脊柱;高频内部信号(goal_registered)不上脊柱
 4. Foxclaw 统一投影:harness 事件与系统事件都被**同一个投影**观测(核心统一验证)

为避免加载 7s 重模型,harness embedding 用不存在的模型名 → 降级 hash(不影响事件验证)。
"""
import os, sys, asyncio, tempfile, shutil
from pathlib import Path
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ["FOXCLAW_EMBEDDING_MODEL"] = "foxclaw-nonexistent-fast"
sys.path.insert(0, str(Path(__file__).parent.parent))

from foxclaw.kernel import EventSpine


def test_spine_pubsub_prefix_projection():
    print("\n【1】EventSpine:前缀订阅 + 投影 + 历史")
    spine = EventSpine()
    got = []
    spine.subscribe("harness", lambda e: got.append(e.topic))
    allseen = []
    spine.project(lambda e: allseen.append(e.topic))
    spine.publish("harness.drift.blocked", {"x": 1})
    spine.publish("memory.ingested", {"y": 2})
    assert got == ["harness.drift.blocked"], "前缀 'harness' 应只命中 harness.*"
    assert allseen == ["harness.drift.blocked", "memory.ingested"], "投影应收到每一条"
    assert len(spine.history()) == 2 and len(spine.history("harness")) == 1
    print("  ✓ 前缀匹配正确;投影全量;历史可按前缀过滤")


def test_systembus_facade():
    print("\n【2】SystemBus 门面:消费者零改 + 汇入脊柱")
    from foxclaw.core.system_bus import SystemBus
    spine = EventSpine()
    seen = []
    spine.project(lambda e: seen.append((e.topic, e.source)))
    bus = SystemBus(spine=spine)
    got = []
    bus.subscribe("execution.completed", lambda m: got.append(m.payload))
    bus.publish("execution.completed", {"task": "t"})
    assert got == [{"task": "t"}], "旧消费者 handler(msg) 仍收到 .payload"
    assert ("execution.completed", "system_bus") in seen, "系统事件应汇入同一脊柱"
    assert bus.history("execution.completed"), "history 门面可用"
    print("  ✓ handler(msg) 兼容;系统事件经脊柱;history 正常")


def test_harness_forwards_to_spine():
    print("\n【3】Harness → 脊柱转发(goal_registered 不上脊柱)")
    from foxclaw.harness.harness import Harness
    from foxclaw.core.thought_chain import ThoughtChain
    d = tempfile.mkdtemp(prefix="spine_h_")
    try:
        spine = EventSpine()
        seen = []
        spine.project(lambda e: seen.append(e.topic))
        h = Harness("tester", ThoughtChain(str(Path(d) / "tc.db")),
                    policy_path=str(Path(d) / "p.yaml"), spine=spine)
        local = []
        h.bus.on("harness_warn", lambda data: local.append(data))
        h.bus.emit("harness_warn", {"a": 1})
        h.bus.emit("goal_registered", {"g": 1})
        assert local == [{"a": 1}], "本地订阅(向后兼容)仍收到"
        assert "harness_warn" in seen, "harness 事件应汇入脊柱"
        assert "goal_registered" not in seen, "高频内部信号不应上脊柱(降噪)"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("  ✓ 本地订阅兼容 + harness 汇入脊柱 + goal_registered 被过滤")


def test_hkc_events_bridge_to_spine():
    print("\n【3b】HKC EventBus → 脊柱桥接(知识事件不再是孤岛;memory.* 刻意不桥)")
    from foxclaw.knowledge import bridge_hkc_events

    class _FakeHKCBus:
        def __init__(self): self._h = {}
        def subscribe(self, ev, h): self._h.setdefault(ev, []).append(h)
        def publish(self, d):
            for h in self._h.get(d.get("event"), []): h(d)

    spine = EventSpine()
    seen = []
    spine.project(lambda e: seen.append((e.topic, e.source, e.payload)))
    bus = _FakeHKCBus()
    assert bridge_hkc_events(bus, spine) is True
    bus.publish({"event": "knowledge.merged", "payload": {"ku_id": "K1"}, "event_id": "EVT_1"})
    bus.publish({"event": "conflict.detected", "payload": {"card": "C1"}})
    bus.publish({"event": "ability.created", "payload": {"key": "A1"}})
    assert ("knowledge.merged", "hkc", {"ku_id": "K1"}) in seen, seen
    assert any(t == "conflict.detected" and s == "hkc" for t, s, _ in seen)
    assert any(t == "ability.created" for t, _, _ in seen)
    bus.publish({"event": "memory.created", "payload": {}})
    assert not any(t == "memory.created" for t, _, _ in seen), "memory.* 不应被桥接"
    assert bridge_hkc_events(None, spine) is False
    print("  ✓ knowledge.merged/conflict/ability 桥到脊柱(source=hkc);memory.* 不桥;None 优雅降级")


def test_unified_projection_via_foxclawos():
    print("\n【4】Foxclaw:harness 事件与系统事件被同一投影统一观测")
    d = tempfile.mkdtemp(prefix="spine_os_")
    try:
        from foxclaw import Foxclaw
        os_ = Foxclaw(data_dir=d, shadow_rounds=50)
        seen = []
        os_.event_spine.project(lambda e: seen.append(e.topic))
        os_.finance.harness.bus.emit("harness_warn", {"agent": "finance"})
        os_.system_bus.publish("execution.completed", {"task": "demo"})
        assert "harness_warn" in seen, "harness 事件应到统一投影"
        assert "execution.completed" in seen, "系统事件应到统一投影"
        assert os_.system_bus.spine is os_.event_spine
        asyncio.run(os_.aclose())
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("  ✓ harness + 系统事件汇入同一脊柱、被同一投影观测(4→1 统一成立)")


def test_ws_projection_safe_and_bounded():
    print("\n【5】WS 投影净化:脏/大 payload 不丢连接、不泛洪(深审修复)")
    import json as _json
    import foxclaw.api as api
    class Weird:
        def __repr__(self): return "<Weird>"
    safe = api._ws_safe_payload({"obj": Weird(), "n": 1})
    _json.dumps(safe)
    big = api._ws_safe_payload({"blob": "x" * 10000})
    assert big.get("_truncated") is True, "超大 payload 应被截断"
    assert api._ws_safe_payload({"a": 1, "b": "ok"}) == {"a": 1, "b": "ok"}, "正常 payload 透传"
    print("  ✓ 非 JSON 对象被 str 化;超大被截断;正常透传")

    d = tempfile.mkdtemp(prefix="spine_ws_")
    try:
        from foxclaw import Foxclaw
        os_ = Foxclaw(data_dir=d, shadow_rounds=50)
        while not api._event_queue.empty():
            api._event_queue.get_nowait()
        api._register_spine_projection(os_)
        os_.event_spine.publish("execution.completed",
                                {"agent_id": "x", "task": "t", "result": Weird()},
                                source="test_ws", correlation_id="corr-ws-1")
        items = []
        while not api._event_queue.empty():
            items.append(api._event_queue.get_nowait())
        assert items, "投影应把事件放进队列"
        for it in items:
            _json.dumps(it)
        topics = {it["event"] for it in items}
        assert "execution.completed" in topics, f"应含 execution.completed,实得 {topics}"
        targeted = [it for it in items if it["event"] == "execution.completed"]
        assert targeted and all(it.get("source") == "test_ws"
                                and it.get("correlation_id") == "corr-ws-1"
                                and isinstance(it.get("ts"), float)
                                for it in targeted), items
        asyncio.run(os_.aclose())
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("  ✓ 脏 result 事件经投影后队列项 JSON 安全(WS 不会静默丢连接)")


def test_ws_receive_json_carries_correlation_envelope():
    """真实 WS 报文顶层必须带 Event 的 ts/source/correlation_id。"""
    old_data = os.environ.get("FOXCLAW_DATA_DIR")
    old_key = os.environ.get("FOXCLAW_API_KEY")
    d = tempfile.mkdtemp(prefix="spine_ws_envelope_")
    os.environ["FOXCLAW_DATA_DIR"] = d
    os.environ["FOXCLAW_API_KEY"] = ""
    try:
        import foxclaw.api as api
        from foxclaw.api import app
        from fastapi.testclient import TestClient
        with TestClient(app) as client:
            os_inst = api.current_os()
            with client.websocket_connect("/ws/harness") as ws:
                while not api._event_queue.empty():
                    api._event_queue.get_nowait()
                evt = os_inst.event_spine.publish(
                    "r3.envelope.test", {"ok": True},
                    source="r3-test", correlation_id="corr-r3-envelope")
                matched = None
                for _ in range(20):
                    msg = ws.receive_json()
                    if msg.get("event") == "r3.envelope.test":
                        matched = msg
                        break
                assert matched is not None, "WS 未收到关联信封事件"
                assert matched["data"] == {"ok": True}
                assert matched["source"] == "r3-test"
                assert matched["correlation_id"] == "corr-r3-envelope"
                assert matched["ts"] == evt.ts
    finally:
        shutil.rmtree(d, ignore_errors=True)
        if old_data is None:
            os.environ.pop("FOXCLAW_DATA_DIR", None)
        else:
            os.environ["FOXCLAW_DATA_DIR"] = old_data
        if old_key is None:
            os.environ.pop("FOXCLAW_API_KEY", None)
        else:
            os.environ["FOXCLAW_API_KEY"] = old_key


def main():
    print("=" * 60)
    print("统一事件脊柱 · EventSpine(P0 第二项)")
    print("=" * 60)
    test_spine_pubsub_prefix_projection()
    test_systembus_facade()
    test_harness_forwards_to_spine()
    test_hkc_events_bridge_to_spine()
    test_unified_projection_via_foxclawos()
    test_ws_projection_safe_and_bounded()
    print("\n" + "=" * 60)
    print("✓ 验证完成:脊柱 + SystemBus门面 + Harness转发 + 统一投影")
    print("=" * 60)


if __name__ == "__main__":
    main()
