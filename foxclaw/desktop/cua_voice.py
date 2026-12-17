"""可选语音管线（Phase 4）：push-to-talk / partial transcript / 本地 STT。

默认关闭；未启用不触碰麦克风。本地 STT 只允许回环地址，禁用代理与环境代理、拒绝重定向；
partial transcript 交由 Decider 判断“是否对当前任务说/请求是否完整”，不确定/不完整不执行。
本地 STT 开启时与 Live 实时模式互斥。
"""
from __future__ import annotations

import ipaddress
import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass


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
class VoiceConfig:
    enabled: bool = False
    stt_url: str = ""
    stt_model: str = ""
    timeout: float = 10.0

    @classmethod
    def from_env(cls) -> "VoiceConfig":
        try:
            timeout = float(os.environ.get("FOXCLAW_STT_TIMEOUT", "") or 10.0)
            if timeout <= 0:
                timeout = 10.0
        except (TypeError, ValueError):
            timeout = 10.0
        return cls(
            enabled=_truthy(os.environ.get("FOXCLAW_VOICE_ENABLED")),
            stt_url=os.environ.get("FOXCLAW_STT_URL", "").strip(),
            stt_model=os.environ.get("FOXCLAW_STT_MODEL", "").strip(),
            timeout=timeout,
        )

    @property
    def local_stt_configured(self) -> bool:
        if not self.stt_url or not self.stt_model:
            return False
        try:
            scheme = urllib.parse.urlparse(self.stt_url).scheme
        except Exception:
            return False
        return scheme in ("http", "https") and _is_loopback_url(self.stt_url)

    @property
    def local_stt_enabled(self) -> bool:
        return bool(self.enabled and self.local_stt_configured)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalSTTClient:
    """仅访问回环地址的本地 STT 客户端；不发送 key、不走代理、拒绝重定向。"""

    def __init__(self, config: VoiceConfig, *, transport=None):
        self.config = config
        self._transport = transport

    def active(self) -> bool:
        return bool(self.config.local_stt_enabled)

    def _opener(self):
        # ProxyHandler({}) 显式清空代理，忽略 HTTP_PROXY/HTTPS_PROXY 环境变量。
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def transcribe(self, audio: bytes) -> dict:
        if not self.active():
            return {"ok": False, "error": "本地 STT 未启用或端点非回环，拒绝访问",
                    "reason": "stt_inactive"}
        if not isinstance(audio, (bytes, bytearray)) or not audio:
            return {"ok": False, "error": "音频为空"}
        try:
            if self._transport is not None:
                data = self._transport(bytes(audio))
            else:
                req = urllib.request.Request(
                    self.config.stt_url, data=bytes(audio), method="POST",
                    headers={"Content-Type": "application/octet-stream",
                             "X-STT-Model": self.config.stt_model})
                with self._opener().open(req, timeout=self.config.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"ok": False, "error": f"STT 请求失败: {type(e).__name__}",
                    "reason": "stt_error"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "STT 响应格式无效"}
        text = str(data.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "STT 无文本", "reason": "empty"}
        return {"ok": True, "text": text}


class VoicePipeline:
    """push-to-talk 会话和 partial 判定；默认关闭时 mic_start 零调用。"""

    def __init__(self, config: VoiceConfig | None = None, *,
                 decider=None, mic_start=None, mic_stop=None,
                 stt_client: LocalSTTClient | None = None):
        self.config = config or VoiceConfig()
        self.decider = decider
        self._mic_start = mic_start
        self._mic_stop = mic_stop
        self.stt_client = stt_client or LocalSTTClient(self.config)
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def start_push_to_talk(self) -> dict:
        if not self.config.enabled:
            return {"ok": False, "status": "disabled",
                    "reason": "语音未启用（默认不常开麦克风）"}
        if self._active:
            return {"ok": False, "status": "already_active", "reason": "录音已在进行"}
        if self._mic_start is None:
            return {"ok": False, "status": "unavailable", "reason": "麦克风采集未接入"}
        try:
            self._mic_start()
        except Exception as e:
            return {"ok": False, "status": "mic_error", "reason": type(e).__name__}
        self._active = True
        return {"ok": True, "status": "recording"}

    def stop_push_to_talk(self) -> None:
        if not self._active:
            return
        self._active = False
        if self._mic_stop is not None:
            try:
                self._mic_stop()
            except Exception:
                pass

    def evaluate_partial(self, text: str, *, task: str = "") -> dict:
        t = str(text or "").strip()
        if not t:
            return {"action": "wait", "reason": "partial 为空", "text": "", "execute": False}
        decider = self.decider
        if decider is None:
            from .cua_decider import CuaDecider
            decider = CuaDecider()
        addressed = decider.is_addressed(t, task or "")
        if addressed != "yes":
            return {"action": "wait", "reason": f"addressed={addressed}",
                    "addressed": addressed, "text": t, "execute": False}
        complete = decider.is_complete(t)
        if complete != "ready":
            return {"action": "wait", "reason": f"complete={complete}",
                    "addressed": addressed, "complete": complete,
                    "text": t, "execute": False}
        return {"action": "execute", "reason": "addressed=yes & complete=ready",
                "addressed": addressed, "complete": complete,
                "text": t, "execute": True}

    def finish_push_to_talk(self, audio: bytes | None = None, *, task: str = "") -> dict:
        self.stop_push_to_talk()
        if not self.config.enabled:
            return {"ok": False, "status": "disabled", "execute": False}
        if audio is None or not audio:
            return {"ok": False, "status": "no_audio", "execute": False}
        tr = self.stt_client.transcribe(audio)
        if not tr.get("ok"):
            return {"ok": False, "status": "stt_failed", "execute": False,
                    "reason": tr.get("error", "stt error")}
        ev = self.evaluate_partial(tr["text"], task=task)
        return {"ok": True, "status": "evaluated", **ev, "transcript": tr["text"]}


def live_allowed_with_local_stt(voice_config: VoiceConfig | None) -> bool:
    """本地 STT 开启时禁止 Live 实时模式，避免麦克风音频外发到实时模型。"""
    if voice_config is None:
        return True
    return not bool(getattr(voice_config, "local_stt_enabled", False))
