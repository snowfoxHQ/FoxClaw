"""可选 CUA 引擎：StreamDLM 门控 + Qwen-CUA 动作建议。

双轨原则（与 docs/internal/Computer-Use流式感知修改基准方案.md 一致）：
- 两个模型端点/模型名都显式配置、且门控探针通过时 active()=True；
- 任一缺失、探针失败、异常 → active()=False，调用方必须原样走标准桌面操控；
- 本模块只产出「候选动作」，不执行、不绕过 PolicyGate/nonce/通道守卫。

不假设任何模型已发布：StreamDLM 权重/API 未公开时，端点由用户自行提供；
未配置即关闭，不产生网络请求。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .cua_backends import BackendMeta, TIER_STRONGEST
from .cua_evidence import record_cua_call
from .cua_mask import (
    auto_sensitive_regions, mask_sensitive_regions, merge_regions, minimal_disclosure,
)

# 视觉通道动作（与 core/channel_policy 的 VISUAL 集合对齐；这里本地判定避免循环依赖）
_VISUAL_PREFIXES = ("mouse:", "keyboard:", "window:")


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class CuaConfig:
    gate_url: str = ""
    cua_url: str = ""
    cua_model: str = ""
    token: str = ""
    timeout: float = 10.0
    probe_ttl: float = 30.0

    @classmethod
    def from_env(cls) -> "CuaConfig":
        def f(name: str, default: float) -> float:
            try:
                v = float(os.environ.get(name, "") or default)
                return v if v > 0 else default
            except (TypeError, ValueError):
                return default
        return cls(
            gate_url=os.environ.get("FOXCLAW_CUA_GATE_URL", "").strip(),
            cua_url=os.environ.get("FOXCLAW_CUA_MODEL_URL", "").strip(),
            cua_model=os.environ.get("FOXCLAW_CUA_MODEL", "").strip(),
            token=os.environ.get("FOXCLAW_CUA_TOKEN", "").strip(),
            timeout=f("FOXCLAW_CUA_TIMEOUT", 10.0),
            probe_ttl=f("FOXCLAW_CUA_PROBE_TTL", 30.0),
        )

    @property
    def configured(self) -> bool:
        return bool(self.gate_url and self.cua_url and self.cua_model)


@dataclass
class GateEvent:
    decision: str
    reason: str = ""
    frame_ref: str = ""
    ts: float = field(default_factory=time.time)


@dataclass
class CuaProposal:
    """引擎的候选动作；approved=False 表示必须回退标准链路。"""
    actions: list[tuple[str, dict]] = field(default_factory=list)
    approved: bool = False
    reason: str = ""
    source: str = ""
    force_hitl: bool = False


class CuaEngine:
    """StreamDLM 门控 + Qwen-CUA 建议的薄 HTTP 客户端。

    HTTP 仅用标准库 urllib，不引入新依赖；所有失败一律 approved=False，
    由调用方原样执行标准链路（fail-open 到已授权的原路径，不是放行未授权动作）：
    原路径本身仍走完整 PolicyGate，因此「回退」不等于绕过安全。
    """

    def __init__(self, config: CuaConfig | None = None, opener=None, *,
                 auditor=None, sensitive_regions=None, observe_uia=None):
        self.config = config or CuaConfig.from_env()
        self._opener = opener or self._http
        self._last_probe = 0.0
        self._probe_ok = False
        self._auditor = auditor
        self._regions = sensitive_regions or []
        self._observe_uia = observe_uia

    def _auto_regions(self) -> list[dict]:
        if not callable(self._observe_uia):
            return []
        try:
            data = self._observe_uia()
        except Exception:
            return []
        tree = data.get("uia") if isinstance(data, dict) and "uia" in data else data
        return auto_sensitive_regions(tree)

    def _mask_frame(self, frame_b64: str) -> tuple[str, bool]:
        if not frame_b64:
            return frame_b64, True
        regions = merge_regions(self._regions, self._auto_regions())
        if not regions:
            return frame_b64, True
        use_minimal = any(
            isinstance(r, dict) and r.get("action") in ("keep", "abstract", "redact")
            for r in regions)
        masked = (minimal_disclosure(frame_b64, regions) if use_minimal
                  else mask_sensitive_regions(frame_b64, regions))
        if not masked.get("masked"):
            return "", False
        return masked.get("image", ""), True

    def _record_call(self, screenshot_b64: str, response: str) -> str:
        if self._auditor is None:
            return ""
        host = urlparse(str(self.config.cua_url or "")).hostname or ""
        local = host in ("127.0.0.1", "localhost", "::1")
        meta = BackendMeta(
            name="cua-legacy", endpoint=host or str(self.config.cua_url or ""),
            region="local" if local else "remote", local=local,
            tier=TIER_STRONGEST, version=str(self.config.cua_model or ""))
        return record_cua_call(self._auditor, meta, screenshot_b64, response)

    @staticmethod
    def _http(url: str, payload: dict, token: str, timeout: float) -> dict:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _post(self, url: str, payload: dict) -> dict:
        return self._opener(url, payload, self.config.token, self.config.timeout)

    def probe(self) -> bool:
        """轻量门控探针：探测端点是否可用；异常/非 WAIT|ANSWER 均视为不可用。"""
        if not self.config.configured:
            self._probe_ok, self._last_probe = False, time.time()
            return False
        try:
            data = self._post(self.config.gate_url, {"mode": "probe", "frame": ""})
            ok = str(data.get("decision", "")).upper() in ("WAIT", "ANSWER")
        except Exception:
            ok = False
        self._probe_ok, self._last_probe = ok, time.time()
        return ok

    def active(self, force: bool = False) -> bool:
        if not self.config.configured:
            return False
        if not force and (time.time() - self._last_probe) < self.config.probe_ttl:
            return self._probe_ok
        return self.probe()

    def gate(self, frame_b64: str = "") -> GateEvent:
        try:
            masked, ok = self._mask_frame(frame_b64)
            if not ok:
                return GateEvent("WAIT", reason="screenshot mask failed")
            data = self._post(self.config.gate_url, {"mode": "gate", "frame": masked})
            decision = str(data.get("decision", "")).upper()
            if decision not in ("WAIT", "ANSWER"):
                return GateEvent("WAIT", reason="gate returned unknown decision")
            return GateEvent(decision, reason=str(data.get("reason", "")),
                             frame_ref=str(data.get("frame_ref", "")))
        except Exception as e:
            return GateEvent("WAIT", reason=f"gate error: {type(e).__name__}")

    def propose(self, frame_b64: str, task_goal: str,
                history: list | None = None, risk_hint: str = "",
                backend: str = "") -> CuaProposal:
        """门控 WAIT 或端点异常 → approved=False（调用方回退标准链路）。"""
        if str(backend or "").strip():
            return CuaProposal(approved=False, reason="显式后端选择需使用可插拔后端模式",
                               source="cua")
        goal = f"{risk_hint} {task_goal}".strip()
        masked, ok = self._mask_frame(frame_b64)
        if not ok:
            return CuaProposal(approved=False, reason="screenshot mask failed", source="cua")
        ev = self.gate(masked)
        if ev.decision != "ANSWER":
            return CuaProposal(approved=False, reason=ev.reason or "gate WAIT", source="gate")
        try:
            data = self._post(self.config.cua_url, {
                "model": self.config.cua_model,
                "task": goal,
                "frame": masked,
                "trigger": ev.reason,
                "history": (history or [])[-5:],
            })
        except Exception as e:
            return CuaProposal(approved=False, reason=f"cua error: {type(e).__name__}",
                               source="cua")
        actions = []
        for item in (data.get("actions") or []):
            if not isinstance(item, dict):
                continue
            action = str(item.get("action", "")).strip()
            if not action.startswith(_VISUAL_PREFIXES):
                continue          # 非视觉动作不交给引擎，保持原链路裁决
            args = item.get("args") or {}
            if not isinstance(args, dict):
                continue
            actions.append((action, args))
        if not actions:
            return CuaProposal(approved=False, reason="no visual action proposed", source="cua")
        self._record_call(masked, str(actions))
        return CuaProposal(actions=actions, approved=True,
                           reason=ev.reason, source="cua")
