"""聊天凭证代理(凭证隔离基准 §6.1 模式 A):Broker 进程内的回环 HTTP 代理。

主进程的 OpenAI SDK 把 base_url 指向本代理(http://127.0.0.1:<port>/llm/<name>)、
api_key 用 Broker 会话令牌;代理校验令牌与登记表(ref→upstream),从 Vault 取出
真凭证注入 Authorization 后转发上游,SSE 流式字节透传。真凭证不出本进程、
不进日志、不进响应。

安全边界:
- 仅绑定 127.0.0.1,端口随机;
- 每请求校验会话令牌(与 stdio IPC 同一令牌,compare_digest);
- 只接受登记过的 credential_ref(登记由治理宿主管理面 llm_admin 完成),
  未登记一律 404 —— 防开放代理;
- 不记录任何请求/响应内容(log_message 置空),上游凭证只进转发头。

可用性语义:代理故障 → 主进程聊天 fail-closed(基准 §5.2),不回退明文 key。
"""
from __future__ import annotations

import hmac
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

# 逐跳头与身份相关头:不透传(host/content-length 由 httpx 重算;
# accept-encoding 剥掉避免上游压缩干扰流式透传;authorization 由本代理重写)。
_STRIP_HEADERS = {"connection", "keep-alive", "te", "trailer", "transfer-encoding",
                  "proxy-authorization", "proxy-authenticate", "host",
                  "content-length", "accept-encoding", "authorization"}


class ChatProxy:
    def __init__(self, vault, session_token: str) -> None:
        self._vault = vault
        self._token = str(session_token or "")
        self._upstreams: dict[str, str] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # ── 登记(治理宿主管理面调用;Agent 不可达) ──────────────────────────

    def register_upstream(self, credential_ref: str, base_url: str) -> None:
        url = (base_url or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("upstream 必须是 http(s) URL")
        with self._lock:
            self._upstreams[str(credential_ref)] = url

    def remove_upstream(self, credential_ref: str) -> None:
        with self._lock:
            self._upstreams.pop(str(credential_ref), None)

    # ── 生命周期 ────────────────────────────────────────────────────────

    def start(self) -> int:
        """启动回环监听(端口随机),返回端口。幂等。"""
        if self._server is not None:
            return self.port
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        threading.Thread(target=self._server.serve_forever,
                         name="cred-chat-proxy", daemon=True).start()
        return self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server = None

    @property
    def port(self) -> int:
        return self._server.server_address[1] if self._server is not None else 0

    # ── 请求处理 ────────────────────────────────────────────────────────

    def _make_handler(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.0:每请求一个连接,流式(SSE)透传到连接关闭,免 chunked 编码处理
            protocol_version = "HTTP/1.0"

            def log_message(self, *args, **kwargs) -> None:
                pass  # 不记录任何内容(请求行/头可能含凭证相关元数据)

            def do_POST(self) -> None:
                self._forward()

            def do_GET(self) -> None:
                self._forward()

            def _json_reply(self, code: int, payload: dict) -> None:
                import json

                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _forward(self) -> None:
                got = self.headers.get("Authorization", "")
                if not got or not hmac.compare_digest(got, f"Bearer {proxy._token}"):
                    self._json_reply(401, {"error": {"message": "unauthorized",
                                                     "type": "proxy_auth_error"}})
                    return
                parts = urlparse(self.path).path.split("/")
                if len(parts) < 3 or parts[1] != "llm" or not parts[2]:
                    self._json_reply(404, {"error": {"message": "not found",
                                                     "type": "proxy_route_error"}})
                    return
                ref = f"llm:{unquote(parts[2])}"
                with proxy._lock:
                    upstream = proxy._upstreams.get(ref)
                if not upstream:
                    self._json_reply(404, {"error": {
                        "message": "credential ref not registered",
                        "type": "proxy_route_error"}})
                    return
                try:
                    secret = proxy._vault.retrieve(ref).decode("utf-8")
                except Exception:
                    self._json_reply(404, {"error": {
                        "message": "credential not available",
                        "type": "proxy_vault_error"}})
                    return
                target = upstream + "/" + "/".join(parts[3:])
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in _STRIP_HEADERS}
                headers["Authorization"] = f"Bearer {secret}"  # 凭证只进转发头
                try:
                    import httpx

                    with httpx.Client(timeout=None, follow_redirects=False) as client:
                        with client.stream(self.command, target, headers=headers,
                                           content=body) as resp:
                            self.send_response(resp.status_code)
                            for k, v in resp.headers.items():
                                if k.lower() not in _STRIP_HEADERS and k.lower() != "content-length":
                                    self.send_header(k, v)
                            self.end_headers()
                            for chunk in resp.iter_bytes():
                                if chunk:
                                    self.wfile.write(chunk)
                                    self.wfile.flush()
                except Exception:
                    try:
                        self._json_reply(502, {"error": {
                            "message": "upstream request failed",
                            "type": "proxy_upstream_error"}})  # 不带异常细节(可能含 URL/头)
                    except Exception:
                        pass

        return Handler
