"""Advisory 通道：云端只产出建议文本，端侧保留执行权。"""
from __future__ import annotations

import os
from collections import deque
from dataclasses import asdict, dataclass

from .edge_cloud import EdgeCloudRouter, StepContext

AGENT_START = "agent_start"
ADVISORY_TAG = "[edge-cloud advisory]"


@dataclass(frozen=True)
class Advisory:
    text: str
    confidence: float = 0.5
    source: str = "cloud"

    def render(self) -> str:
        return f"{ADVISORY_TAG} (confidence={self.confidence:.2f}) {self.text}"

    def to_dict(self) -> dict:
        return asdict(self)


class AdvisoryChannel:
    def __init__(self, *, advisor=None, router=None, enabled=None, max_chars: int = 1200):
        self.advisor = advisor
        self.router = router or EdgeCloudRouter()
        if enabled is None:
            raw = os.environ.get("FOXCLAW_EDGE_CLOUD_ADVISORY", "").strip().lower()
            enabled = raw in ("1", "true", "yes")
        self.enabled = bool(enabled)
        self.max_chars = max(1, int(max_chars))
        self.recent: deque[dict] = deque(maxlen=100)

    def is_eligible(self, *, sensitive: bool = False,
                    unmasked_screenshot: bool = False,
                    secret_ref: str = "") -> bool:
        return (self.enabled and self.advisor is not None
                and not sensitive and not unmasked_screenshot and not secret_ref)

    def _normalize(self, raw) -> Advisory | None:
        if raw is None:
            return None
        if isinstance(raw, Advisory):
            text, conf = raw.text, raw.confidence
        elif isinstance(raw, dict):
            text, conf = raw.get("text") or "", raw.get("confidence", 0.5)
        else:
            text, conf = str(raw), 0.5
        text = str(text or "").strip()[:self.max_chars]
        if not text:
            return None
        try:
            conf = max(0.0, min(1.0, float(conf)))
        except (TypeError, ValueError):
            conf = 0.5
        return Advisory(text=text, confidence=conf)

    def request(self, task: str, *, agent_id: str = "", conf: float = 1.0,
                harness_status: str = "PASS", sensitive: bool = False,
                unmasked_screenshot: bool = False, secret_ref: str = "",
                skill=None) -> Advisory | None:
        if not self.is_eligible(sensitive=sensitive,
                                unmasked_screenshot=unmasked_screenshot,
                                secret_ref=secret_ref):
            return None
        decision = self.router.route(StepContext(
            agent_id=agent_id, conf=conf, harness_status=harness_status), skill)
        if decision.action == "blocked" or decision.degraded:
            return None
        adv = self._normalize(self.advisor(task, agent_id=agent_id))
        if adv is not None:
            self.recent.append(adv.to_dict())
        return adv

    def attach(self, hooks):
        def _on_agent_start(ctx):
            adv = self.request(
                str(ctx.get("task") or ""),
                agent_id=str(ctx.get("agent_id") or ""),
                conf=float(ctx.get("conf", 1.0) or 1.0),
                harness_status=str(ctx.get("harness_status") or "PASS"),
                sensitive=bool(ctx.get("sensitive")),
                unmasked_screenshot=bool(ctx.get("unmasked_screenshot")),
                secret_ref=str(ctx.get("secret_ref") or ""),
                skill=ctx.get("skill"),
            )
            return {"additional_context": adv.render()} if adv else {}

        hooks.register(AGENT_START, _on_agent_start, name="edge_cloud_advisory")
        return _on_agent_start
