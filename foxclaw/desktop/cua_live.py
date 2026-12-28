"""Live 实时模型预览（Phase 4）：独立 opt-in provider 轨道，不替代默认循环。

默认关闭且非回环端点需显式 allow_cloud；未激活零网络请求。Live 只产文本/工具调用候选，
工具调用逐条经同一个 desktop_act（默认 dry_run，drive 需显式指定）；本地 STT 开启时禁用。
"""
from __future__ import annotations

import ipaddress
import json
import os
import urllib.parse
from dataclasses import dataclass

_QS_TOOLS = [{
    "type": "function",
    "name": "desktop_act",
    "description": (
        "提交一个桌面操作候选。action 如 mouse:click、keyboard:type、mouse:scroll、"
        "window:focus、ui:invoke 等；args 为动作参数字典。只提交你需要执行的动作，"
        "不要声称已经执行；上层仍会逐条过安全边界与确认。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "args": {"type": "object"},
        },
        "required": ["action", "args"],
    },
}]
_QS_INSTRUCTIONS = (
    "你是 FoxClaw 桌面操控实时预览助手。需要操作桌面时必须调用 desktop_act 工具；"
    "不要直接声称已执行任何操作；不确定时用 ask/简短文本说明。"
)


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _is_loopback_url(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(str(url or "")).hostname or ""
    except Exception:
        return False
    host = host.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class LiveConfig:
    enabled: bool = False
    url: str = ""
    model: str = ""
    token: str = ""
    timeout: float = 20.0
    allow_cloud: bool = False

    @classmethod
    def from_env(cls) -> "LiveConfig":
        try:
            timeout = float(os.environ.get("FOXCLAW_CUA_LIVE_TIMEOUT", "") or 20.0)
            if timeout <= 0:
                timeout = 20.0
        except (TypeError, ValueError):
            timeout = 20.0
        return cls(
            enabled=_truthy(os.environ.get("FOXCLAW_CUA_LIVE_ENABLED")),
            url=os.environ.get("FOXCLAW_CUA_LIVE_URL", "").strip(),
            model=os.environ.get("FOXCLAW_CUA_LIVE_MODEL", "").strip(),
            token=os.environ.get("FOXCLAW_CUA_LIVE_TOKEN", "").strip(),
            timeout=timeout,
            allow_cloud=_truthy(os.environ.get("FOXCLAW_CUA_LIVE_ALLOW_CLOUD")),
        )

    @property
    def scheme_ok(self) -> bool:
        try:
            return urllib.parse.urlparse(str(self.url or "")).scheme in (
                "http", "https", "ws", "wss")
        except Exception:
            return False

    @property
    def local(self) -> bool:
        return _is_loopback_url(self.url)

    @property
    def configured(self) -> bool:
        if not self.enabled or not self.url or not self.model or not self.scheme_ok:
            return False
        return self.local or bool(self.allow_cloud)


def _cancel_requested(cancel_check) -> bool:
    if cancel_check is None:
        return False
    try:
        return bool(cancel_check())
    except Exception:
        return True


class QwenRealtimeTransport:
    """百炼 Qwen-Omni-Realtime WebSocket 适配器（同步 transport(prompt)->events）。

    只把模型输出归一化为 text / tool_call 事件；不执行动作、不持久化内容。
    未配置 Key / 连接失败 / 协议错误一律返回空事件列表（fail-closed）。
    """

    def __init__(self, config: LiveConfig, *, api_key: str | None = None,
                 ws_factory=None, max_events: int = 120):
        self.config = config
        self.api_key = (api_key or config.token
                        or os.environ.get("DASHSCOPE_API_KEY", "")).strip()
        self._ws_factory = ws_factory
        self.max_events = max(1, int(max_events))

    def _url(self) -> str:
        url = str(self.config.url or "")
        try:
            parsed = urllib.parse.urlparse(url)
            query = urllib.parse.parse_qs(parsed.query)
            if "model" not in query and self.config.model:
                sep = "&" if parsed.query else "?"
                url = f"{url}{sep}model={urllib.parse.quote(self.config.model)}"
        except Exception:
            pass
        return url

    def _connect(self):
        if self._ws_factory is not None:
            return self._ws_factory(self._url(), {
                "Authorization": f"Bearer {self.api_key}"})
        from websockets.sync.client import connect as ws_connect
        return ws_connect(
            self._url(),
            additional_headers={"Authorization": f"Bearer {self.api_key}"},
            open_timeout=self.config.timeout,
            close_timeout=2.0)

    @staticmethod
    def _recv(ws, timeout: float) -> dict:
        raw = ws.recv(timeout=timeout)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def exchange(self, prompt: str) -> list[dict]:
        if not self.api_key:
            return []
        events: list[dict] = []
        ws = None
        try:
            ws = self._connect()
            timeout = max(1.0, float(self.config.timeout))
            created = False
            for _ in range(8):
                ev = self._recv(ws, timeout)
                if ev.get("type") == "session.created":
                    created = True
                    break
                if ev.get("type") == "error":
                    return []
            if not created:
                return []
            ws.send(json.dumps({
                "type": "session.update",
                "session": {
                    "modalities": ["text"],
                    "instructions": _QS_INSTRUCTIONS,
                    "tools": _QS_TOOLS,
                    "turn_detection": None,
                },
            }))
            updated = False
            for _ in range(8):
                ev = self._recv(ws, timeout)
                if ev.get("type") == "session.updated":
                    updated = True
                    break
                if ev.get("type") == "error":
                    return []
            if not updated:
                return []
            ws.send(json.dumps({
                "type": "conversation.item.create",
                "item": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text",
                                 "text": str(prompt or "")[:4000]}],
                },
            }))
            ws.send(json.dumps({
                "type": "response.create",
                "response": {"modalities": ["text"]},
            }))
            for _ in range(self.max_events):
                ev = self._recv(ws, timeout)
                typ = ev.get("type")
                if typ == "error":
                    break
                if typ in ("response.text.delta", "response.output_text.delta"):
                    delta = ev.get("delta") or ev.get("text")
                    if isinstance(delta, str) and delta:
                        events.append({"type": "text", "text": delta})
                    continue
                if typ == "response.function_call_arguments.done":
                    if ev.get("name") != "desktop_act":
                        continue
                    try:
                        args = json.loads(ev.get("arguments") or "{}")
                    except Exception:
                        continue
                    if not isinstance(args, dict):
                        continue
                    action = str(args.get("action") or "").strip()
                    act_args = args.get("args")
                    if action and isinstance(act_args, dict):
                        events.append({"type": "tool_call", "action": action,
                                       "args": act_args})
                    continue
                if typ == "response.done":
                    break
            return events
        except Exception:
            return []
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

    def __call__(self, prompt: str = "") -> list[dict]:
        return self.exchange(prompt)


def build_qwen_realtime_transport(config: LiveConfig, **kwargs):
    """按 LiveConfig 构造百炼实时 transport；非 ws/wss 或缺少 Key 返回 None。"""
    scheme = urllib.parse.urlparse(str(config.url or "")).scheme
    if scheme not in ("ws", "wss"):
        return None
    key = (config.token or os.environ.get("DASHSCOPE_API_KEY", "")).strip()
    if not key:
        return None
    return QwenRealtimeTransport(config, api_key=key, **kwargs)


class CuaLiveSession:
    """实时事件消费器：transport(prompt) 可返回事件可迭代（fake/真实适配器注入）。"""

    def __init__(self, config: LiveConfig | None = None, *, transport=None,
                 voice_config=None, validator=None):
        self.config = config or LiveConfig()
        self._transport = transport if transport is not None \
            else build_qwen_realtime_transport(self.config)
        self._voice_config = voice_config
        self.validator = validator

    def active(self) -> bool:
        if not self.config.configured:
            return False
        if not callable(self._transport):
            return False
        from .cua_voice import live_allowed_with_local_stt
        return live_allowed_with_local_stt(self._voice_config)

    def stream_events(self, *, prompt: str = "", cancel_check=None):
        if not self.active():
            return iter(())
        try:
            result = self._transport(prompt)
        except Exception:
            return iter(())
        if isinstance(result, dict):
            result = [result]

        def _gen():
            try:
                for ev in result:
                    if _cancel_requested(cancel_check):
                        return
                    yield ev
            except Exception:
                return

        return _gen()

    async def apply_tool_call(self, desktop_act_fn, event: dict, *, mode: str = "",
                              validator=None, task_context=None, **act_kwargs) -> dict:
        if not self.active():
            return {"ok": False, "status": "live_inactive",
                    "reason": "Live 未启用或与本地 STT 冲突"}
        if not isinstance(event, dict) or event.get("type") != "tool_call":
            return {"ok": False, "status": "invalid_event", "reason": "事件不是 tool_call"}
        action = str(event.get("action") or "").strip()
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        if not action:
            return {"ok": False, "status": "invalid_event", "reason": "缺少 action"}
        val = validator if validator is not None else self.validator
        if val is not None:
            try:
                vres = val.validate(action, args)
            except Exception as e:
                vres = {"ok": False, "reason": f"校验异常: {type(e).__name__}"}
            if not isinstance(vres, dict) or not vres.get("ok"):
                reason = vres.get("reason", "校验失败") if isinstance(vres, dict) else "校验失败"
                return {"ok": False, "status": "validation_failed",
                        "reason": reason, "action": action}
        kw = {k: v for k, v in act_kwargs.items()
              if k not in ("confirmed", "confirm_nonce")}
        kw["confirmed"] = False
        kw["confirm_nonce"] = ""
        kw["mode"] = str(mode or "dry_run")
        try:
            r = await desktop_act_fn(action, args, **kw)
        except Exception as e:
            return {"ok": False, "status": "execution_error",
                    "reason": f"执行边界异常: {type(e).__name__}", "action": action}
        if not isinstance(r, dict):
            r = {"ok": True, "data": r}
        if r.get("confirm_nonce"):
            pending = [{"action": action, "args": args,
                        "confirm_nonce": r["confirm_nonce"],
                        "confirm_expires_at": r.get("confirm_expires_at"),
                        "decision_id": r.get("decision_id")}]
            return {"ok": False, "status": "confirm_required",
                    "reason": r.get("reason") or "高风险动作需确认",
                    "action": action, "confirm_nonce": pending[0]["confirm_nonce"],
                    "pending_actions": pending, "result": r}
        if (r.get("denied") or r.get("level") in ("deny", "blocked")
                or r.get("ok") is False):
            status = "blocked" if (r.get("denied") or r.get("level") in
                                   ("deny", "blocked")) else "execution_failed"
            return {"ok": False, "status": status,
                    "reason": r.get("reason") or r.get("error") or "动作未通过执行边界",
                    "action": action, "result": r}
        if val is not None:
            try:
                val.observe_result(action, args, r)
            except Exception:
                pass
        return {"ok": True, "status": "executed", "action": action, "result": r}

    async def run(self, desktop_act_fn, *, prompt: str = "", mode: str = "",
                  validator=None, cancel_check=None, task_context=None,
                  **act_kwargs) -> dict:
        if not self.active():
            return {"ok": False, "status": "live_inactive",
                    "reason": "Live 未启用或与本地 STT 冲突",
                    "results": [], "events": 0, "texts": []}
        results: list[dict] = []
        texts: list[str] = []
        events = 0
        for ev in self.stream_events(prompt=prompt, cancel_check=cancel_check):
            if _cancel_requested(cancel_check):
                return {"ok": False, "status": "cancelled", "reason": "已取消",
                        "results": results, "events": events, "texts": texts}
            if not isinstance(ev, dict):
                continue
            events += 1
            typ = ev.get("type")
            if typ == "text":
                t = ev.get("text")
                if isinstance(t, str) and t:
                    texts.append(t[:2000])
                continue
            if typ == "done":
                if task_context is not None:
                    try:
                        task_context.set_candidate_terminal("done")
                    except Exception:
                        pass
                return {"ok": True, "status": "done_candidate",
                        "candidate_terminal": "done", "results": results,
                        "events": events, "texts": texts}
            if typ == "tool_call":
                out = await self.apply_tool_call(
                    desktop_act_fn, ev, mode=mode, validator=validator,
                    task_context=task_context, **act_kwargs)
                results.append(out)
                if not out.get("ok"):
                    return {"ok": False, "status": out.get("status", "blocked"),
                            "reason": out.get("reason", ""),
                            "pending_actions": out.get("pending_actions", []),
                            "results": results, "events": events, "texts": texts}
                continue
        return {"ok": True, "status": "completed", "results": results,
                "events": events, "texts": texts}
