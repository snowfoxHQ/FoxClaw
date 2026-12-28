"""可插拔 CUA 后端：统一动作空间、风险路由、失败分类、注册表。"""

from foxclaw.desktop.cua_backends import (
    BackendMeta, BackendRegistry, CuaAction, TIER_LOCAL, route_backend, normalize_actions, classify_cua_error,
    _CONTENT_FILTERED, _VERSION_DRIFT,
)
from foxclaw.core import failure_policy as fp


class DummyBackend:
    def __init__(self, name, tier=TIER_LOCAL, local=True):
        self.meta = BackendMeta(name=name, endpoint="", region="local",
                                local=local, tier=tier)


def test_registry_resolve_fail_closed():
    r = BackendRegistry()
    r.register(DummyBackend("local"))
    assert r.names() == ["local"]
    assert r.get("local").meta.name == "local"
    assert r.get("nope") is None


def test_route_high_risk_to_strongest_with_hitl():
    route = route_backend("帮我把这笔订单付款并提交下单",
                          ["local", "claude"], strongest_name="claude")
    assert route.backend_name == "claude" and route.force_hitl is True


def test_route_high_risk_without_strongest_refuses():
    route = route_backend("删除所有文件", ["local"], strongest_name="claude")
    assert route.backend_name == "" and route.force_hitl is True


def test_route_low_risk_prefers_local():
    route = route_backend("滚动页面查找价格", ["local", "claude"],
                          default="claude", local_name="local")
    assert route.backend_name == "local" and route.force_hitl is False


def test_route_default_and_no_backend_fail_closed():
    assert route_backend("打开设置", ["local", "gpt"], default="gpt").backend_name == "gpt"
    assert route_backend("打开设置", [], default="gpt").backend_name == ""


def test_risk_vocab_consistent_between_router_and_decider():
    from foxclaw.desktop.cua_decider import CuaDecider
    d = CuaDecider()
    for text in ("发送邮件", "提交订单", "安装软件", "delete file", "purchase item"):
        assert route_backend(text, ["local", "claude"],
                             strongest_name="claude").force_hitl is True
        assert d.assess_risk(text) == "high"


def test_normalize_schema_aliases_and_filter():
    raw = [
        {"action": "left_click", "x": 5, "y": 6},
        {"type": "type", "args": {"text": "hi"}},
        {"action": "shell:run", "args": {"command": "x"}},   # CLI，保留
        {"action": "destroy_everything", "args": {}},         # 未知，过滤
        {"action": "mouse:click", "args": "bad"},             # args 非 dict，过滤
        "not a dict",
    ]
    acts = normalize_actions(raw)
    assert [a.type for a in acts] == ["mouse:click", "keyboard:type", "shell:run"]
    assert acts[0].channel == "gui" and acts[2].channel == "cli"
    assert acts[0].args == {"x": 5, "y": 6}


def test_normalize_empty_is_safe():
    assert normalize_actions(None) == []


def test_classify_timeout_and_429_retryable():
    assert classify_cua_error("请求超时 timeout").action == fp.RETRY
    assert classify_cua_error("HTTP 429 rate limit").action == fp.RETRY


def test_classify_content_filtered_no_retry():
    d = classify_cua_error("content_policy violation")
    assert d.kind == _CONTENT_FILTERED and d.action == fp.HAND_TO_HUMAN


def test_classify_version_drift_leaves_trace():
    d = classify_cua_error("model not found: old-version")
    assert d.kind == _VERSION_DRIFT and d.action == fp.NONE


def test_cua_action_immutable_and_defaults():
    a = CuaAction("mouse:click")
    assert a.args == {} and a.channel == "gui"
    assert normalize_actions([{"action": "mouse:scroll", "args": {"dy": 3}}])[0].args == {"dy": 3}
