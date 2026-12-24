"""FoxClaw — 观察权限通道 (Observation Permission ·)。

感知(读屏/读页/读剪贴板)与操作(写/发/付)是正交风险:感知暴露隐私,操作产生
副作用。观察通道独立授权,不复用操作通道的 read;未授权一律 fail-closed。

本模块不 import permission(与操作通道并列);PolicyGate.check_observation 按 channel
分流到这里。
"""
from __future__ import annotations

import fnmatch
import json
import threading
import time
import uuid
from dataclasses import dataclass, field

from ..core.injection_guard import taint_level, wrap_untrusted

# 已知感知 source 白名单(约束7:未声明 source → fail-closed)。
_KNOWN_SOURCES = {"screen", "browser", "clipboard", "uia", "windows", "ocr"}
DEFAULT_OBSERVE_ALLOW = ("screen:*", "windows:*", "uia:*", "ocr:*")


def screen_capture_request(region=None, target="") -> tuple[str, dict, str]:
    """归一化 screen_capture 参数 → (观察 scope, perceive kwargs, error)。

    scope 精确反映截取范围：full / region:x:y:w:h / window:target，
    使 screen:window:*、screen:region:* 之类的授权规则可精确放行或拒绝。
    """
    if region is not None and target not in (None, ""):
        return "", {}, "region 与 target 不能同时提供"
    if region is not None:
        if not isinstance(region, dict):
            return "", {}, "region 必须是对象"
        vals = {}
        for key in ("x", "y", "width", "height"):
            if key not in region:
                return "", {}, f"region 缺少 {key}"
            try:
                vals[key] = int(region[key])
            except (TypeError, ValueError):
                return "", {}, f"region.{key} 必须是整数"
        if vals["width"] <= 0 or vals["height"] <= 0:
            return "", {}, "region 宽高必须为正整数"
        scope = "region:{}:{}:{}:{}".format(
            vals["x"], vals["y"], vals["width"], vals["height"])
        return scope, {"region": vals}, ""
    if target not in (None, ""):
        text = str(target).strip()
        if not text:
            return "", {}, "target 不能为空"
        return f"window:{text}", {"target": text}, ""
    return "full", {}, ""


def observe_allow_rules(env_value: str | None) -> list[str]:
    """桌面感知默认白名单；留空用默认，none 显式全关。"""
    if env_value is None or not str(env_value).strip():
        return list(DEFAULT_OBSERVE_ALLOW)
    items = [s.strip() for s in str(env_value).split(",") if s.strip()]
    if [s.lower() for s in items] == ["none"]:
        return []
    return items


@dataclass(frozen=True)
class ObservationDecision:
    decision: str        # "allow" | "deny"
    reason: str = ""
    stage: int = 0


@dataclass
class ObservationRules:
    """观察授权规则:allow / deny 均为 `source:scope` fnmatch 模式。"""
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)


def _hits(patterns: list[str], key: str) -> bool:
    return any(fnmatch.fnmatch(key, p) for p in patterns)


def evaluate_observation(obs, rules: ObservationRules | None = None) -> ObservationDecision:
    """观察通道判定(鸭子类型:取 obs.source / obs.scope)。

 顺序:未声明 source → fail-closed 拒;deny 命中 → 拒;allow 命中(scope 覆盖) → 放;
 其余 → 拒(未授权不观察)。污点不在此层判定—— 污点传播由 taint_level(source)
 按来源单一事实源决定(见 observe),sensitivity 仅是 的意图语义标签。
 """
    rules = rules or ObservationRules()
    source = getattr(obs, "source", "")
    scope = getattr(obs, "scope", "")
    key = f"{source}:{scope}"

    if source not in _KNOWN_SOURCES:
        return ObservationDecision("deny", f"未声明感知源,fail-closed: {source}", stage=1)
    if _hits(rules.deny, key) or _hits(rules.deny, f"{source}:*"):
        return ObservationDecision("deny", f"命中观察 deny 规则: {key}", stage=1)
    if _hits(rules.allow, key) or _hits(rules.allow, f"{source}:*"):
        return ObservationDecision("allow", f"命中观察 allow 规则: {key}", stage=2)
    return ObservationDecision("deny", f"未授权观察: {key}", stage=1)


@dataclass
class ObservationResult:
    """感知准入的最终产物。allowed=False 时无 wrapped/raw/taint(未感知)。

    wrapped 是唯一可注入决策上下文的文本——已过 wrap_untrusted(source),任何消费方
    拿到它都天然带 source + nonce + 伪造授权告警;未包装的感知数据在此结构外无出口。
    """
    allowed: bool
    source: str
    scope: str
    wrapped: str = ""
    raw: object = None
    taint: int = 0
    reason: str = ""
    decision_id: str = ""


def _serialize(raw) -> str:
    """感知结果 → 可注入文本。str 原样;dict/list 走 json(结构化语义);其余 str()。"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (dict, list)):
        return json.dumps(raw, ensure_ascii=False, default=str)
    return str(raw)


async def observe(policy_gate, perceive, source, scope, sensitivity="public",
                  rules=None, perceive_kwargs: dict | None = None, *,
                  delta_cache=None, delta: bool = False,
                  delta_target: str = "") -> ObservationResult:
    """统一感知准入边界。Agent 与 API 共用;perceive 依赖注入(不 import browser)。

 硬约束:先 check_observation 后 perceive——deny 时绝不到达 perceive;放行后的结果
 必过 wrap_untrusted(source) 才返回,未包装感知数据无出口。污点按来源分级
 (taint_level(source)):browser=个人数据级、screen=最高敏感级。
 """
    from .intent import ObservationIntent
    verdict = policy_gate.check_observation(
        ObservationIntent(source, scope, sensitivity), rules=rules)
    if not verdict.allowed:
        return ObservationResult(False, source, scope, reason=verdict.reason,
                                 decision_id=verdict.decision_id)
    raw = await perceive(**(perceive_kwargs or {}))
    payload = raw
    if delta and delta_cache is not None and source in ("uia", "ocr"):
        try:
            diff = delta_cache.update(source, raw, target=delta_target)
            if diff is not None:
                payload = diff
        except Exception:
            pass  # 增量计算失败时安全回退全量，授权与污点不变
    wrapped = wrap_untrusted(_serialize(payload), source=source)
    return ObservationResult(True, source, scope, wrapped=wrapped, raw=raw,
                             taint=taint_level(source), decision_id=verdict.decision_id)


@dataclass
class ObservationLease:
    """一次观察授权的可续期/可吊销租约；每帧继承 decision_id 与 taint。"""
    lease_id: str
    source: str
    scope: str
    decision_id: str
    taint: int
    created_at: float
    expires_at: float
    sensitivity: str = "sensitive"
    revoked: bool = False

    def valid(self, now: float) -> bool:
        return (not self.revoked) and float(now) < self.expires_at

    def public(self) -> dict:
        return {
            "lease_id": self.lease_id, "source": self.source, "scope": self.scope,
            "decision_id": self.decision_id, "taint": self.taint,
            "created_at": self.created_at, "expires_at": self.expires_at,
            "sensitivity": self.sensitivity,
        }


class ObservationLeaseStore:
    """观察流租约存储：授权一次、逐帧继承 decision_id/taint，过期/吊销即失效。

    grant 先走既有 PolicyGate.check_observation（与单帧 observe 同一授权评估器）；
    deny 时不创建租约，调用方必须零采集。租约数量有界，防止无界内存。
    """

    def __init__(self, *, max_leases: int = 64):
        self._leases: dict[str, ObservationLease] = {}
        self._max = max(1, int(max_leases))
        self._lock = threading.Lock()

    @staticmethod
    def _drop_expired_locked(leases: dict, now: float) -> None:
        for lid in [k for k, v in leases.items() if not v.valid(now)]:
            leases.pop(lid, None)

    def grant(self, policy_gate, *, source: str, scope: str,
              sensitivity: str = "sensitive", rules: "ObservationRules | None" = None,
              ttl: float = 60.0, now: float | None = None) -> ObservationLease | None:
        if not source or not scope:
            return None
        try:
            ttl = float(ttl)
        except (TypeError, ValueError):
            return None
        if ttl <= 0:
            return None
        from .intent import ObservationIntent
        verdict = policy_gate.check_observation(
            ObservationIntent(source, scope, sensitivity), rules=rules)
        if not verdict.allowed:
            return None
        ts = time.time() if now is None else float(now)
        lease = ObservationLease(
            lease_id=uuid.uuid4().hex, source=source, scope=scope,
            decision_id=verdict.decision_id, taint=taint_level(source),
            created_at=ts, expires_at=ts + ttl, sensitivity=sensitivity)
        with self._lock:
            self._drop_expired_locked(self._leases, ts)
            while len(self._leases) >= self._max:
                oldest = min(self._leases.values(), key=lambda x: x.created_at)
                self._leases.pop(oldest.lease_id, None)
            self._leases[lease.lease_id] = lease
        return lease

    def get(self, lease_id: str, *, now: float | None = None) -> ObservationLease | None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            lease = self._leases.get(str(lease_id or ""))
            if lease is None or not lease.valid(ts):
                return None
            return lease

    def refresh(self, lease_id: str, *, ttl: float | None = None,
                now: float | None = None) -> ObservationLease | None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            lease = self._leases.get(str(lease_id or ""))
            if lease is None or not lease.valid(ts):
                return None
            if ttl is not None:
                try:
                    ttl_f = float(ttl)
                except (TypeError, ValueError):
                    return None
                if ttl_f <= 0:
                    return None
                lease.expires_at = ts + ttl_f
            else:
                original = max(lease.expires_at - lease.created_at, 1e-3)
                lease.expires_at = max(lease.expires_at, ts + original)
            return lease

    def revoke(self, lease_id: str) -> bool:
        with self._lock:
            lease = self._leases.pop(str(lease_id or ""), None)
        if lease is None:
            return False
        lease.revoked = True
        return True

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._leases)
            self._leases.clear()
        return n

    def active(self, *, now: float | None = None) -> list[ObservationLease]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._drop_expired_locked(self._leases, ts)
            return list(self._leases.values())
