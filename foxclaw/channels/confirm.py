"""渠道确认回复处理(opt-in):复用 ConfirmationBroker,不另造确认语义。"""
from __future__ import annotations


class ChannelConfirmHandler:
    """把「确认 <nonce>」转成对已签发候选动作的消费。

    pending_lookup(nonce) 必须返回该 nonce 对应的 {action, args};确认 A 只能执行 A
    由 ConfirmationBroker 的 action/args 指纹校验保证,渠道层不做宽泛布尔放行。
    """

    PREFIXES = ("确认:", "确认：", "确认 ", "approve:")

    def __init__(self, broker, pending_lookup):
        if not callable(pending_lookup):
            raise ValueError("pending_lookup 必须是可调用对象")
        self.broker = broker
        self.pending_lookup = pending_lookup

    def parse_nonce(self, text: str) -> str | None:
        value = str(text or "").strip()
        lowered = value.lower()
        for prefix in self.PREFIXES:
            if lowered.startswith(prefix.lower()):
                nonce = value[len(prefix):].strip()
                return nonce or None
        return None

    def __call__(self, msg, context: dict) -> dict | None:
        nonce = self.parse_nonce(getattr(msg, "text", ""))
        if not nonce:
            return None
        pending = self.pending_lookup(nonce)
        if not isinstance(pending, dict):
            return {"result": "没有找到该确认码对应的待确认动作。",
                    "confirmation": {"ok": False, "reason": "unknown_pending"}}
        ok, reason = self.broker.consume(
            str(context.get("session_id") or ""), nonce,
            action=str(pending.get("action") or ""),
            args=pending.get("args"))
        result = {"ok": ok, "reason": reason, "action": pending.get("action", "")}
        if not ok:
            return {"result": f"确认无效({reason}),未执行任何动作。",
                    "confirmation": result}
        return {"result": f"已确认动作:{pending.get('action') or nonce}",
                "confirmed": True, "confirm_nonce": nonce,
                "pending": pending, "confirmation": result}
