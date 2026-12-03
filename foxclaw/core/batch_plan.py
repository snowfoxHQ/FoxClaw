"""批量操作两阶段锁定 (A7)。

阶段一 prepare:把整批操作规范化、锁定为一次性 plan_id(绑定会话 + TTL)。
阶段二 execute:携带 plan_id 与原始 ops;逐条对照锁定集校验,任何计划外
操作(改 action / 改参数 / 新增 / 删减 / 重排)整批拒绝,不部分执行。

设计取舍:
- 不引入新的持久化,与 ConfirmationBroker 同为内存态(进程重启即失效);
- 指纹用 json(sort_keys) 规范化,与 confirm_nonce.action_fingerprint 同思路;
- 一次消费即作废,TTL 内未用自动过期;
- 不信任调用方自报 confirmed:必须持有 prepare 返回的 plan_id。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass, field


def op_fingerprint(op: dict) -> str:
    """单条操作的规范化指纹(字典序无关,排除空值差异)。"""
    try:
        payload = json.dumps(op or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        payload = repr(op)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def plan_fingerprints(ops: list) -> list[str]:
    """整批指纹序列(顺序敏感:重排也算计划外)。"""
    if not isinstance(ops, list) or not ops:
        raise ValueError("批量计划需要非空 ops 列表")
    if len(ops) > 100:
        raise ValueError("批量计划上限 100 条")
    return [op_fingerprint(op) for op in ops if isinstance(op, dict)] or None  # type: ignore[return-value]


@dataclass
class BatchPlan:
    plan_id: str
    action: str
    session: str
    fingerprints: list[str]
    issued: float = field(default_factory=time.time)
    expires: float = 0.0
    used: bool = False

    def to_dict(self) -> dict:
        return {"plan_id": self.plan_id, "action": self.action,
                "session": self.session, "op_count": len(self.fingerprints),
                "expires_at": self.expires, "used": self.used}


class BatchPlanBroker:
    """签发 / 校验批量计划锁定。与 ConfirmationBroker 同款 fail-closed 语义。"""

    def __init__(self, ttl: float = 300.0, max_pending: int = 128,
                 clock=time.time):
        self.ttl = float(ttl)
        self.max_pending = max(8, int(max_pending))
        self._clock = clock
        self._items: dict[str, BatchPlan] = {}
        self._lock = threading.Lock()

    def issue(self, session: str, action: str, ops: list) -> dict:
        fps = plan_fingerprints(ops)
        if not fps:
            return {"ok": False, "error": "批量计划无有效操作"}
        now = self._clock()
        plan = BatchPlan(plan_id=secrets.token_hex(8), action=action or "",
                         session=session or "", fingerprints=fps,
                         issued=now, expires=now + self.ttl)
        with self._lock:
            self._prune(now)
            if len(self._items) >= self.max_pending:
                return {"ok": False, "error": "待确认批量计划过多,请稍后重试"}
            self._items[plan.plan_id] = plan
        return {"ok": True, "plan_id": plan.plan_id,
                "action": plan.action, "op_count": len(fps),
                "expires_at": plan.expires,
                "fingerprints": fps}

    def consume(self, session: str, plan_id: str, action: str, ops: list) -> tuple[bool, str]:
        """校验整批与锁定集一致;通过则原子作废。任何不一致都拒绝且不消费。"""
        now = self._clock()
        with self._lock:
            plan = self._items.get(plan_id or "")
            if plan is None:
                return False, "批量计划不存在或已使用"
            if plan.used:
                return False, "批量计划已使用"
            if now > plan.expires:
                self._items.pop(plan_id, None)
                return False, "批量计划已过期"
            if plan.session != (session or ""):
                return False, "批量计划与当前会话不匹配"
            if plan.action != (action or ""):
                return False, "批量计划与动作不匹配"
            try:
                got = plan_fingerprints(ops)
            except ValueError as e:
                return False, str(e)
            if got != plan.fingerprints:
                return False, "批量操作与锁定集不一致(计划外操作),整批拒绝"
            plan.used = True
            return True, ""

    def _prune(self, now: float) -> None:
        for pid, p in list(self._items.items()):
            if now > p.expires or p.used:
                self._items.pop(pid, None)
