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
# accept-encoding 剥掉避免上游压缩干扰流式透传;authorization 与 x-api-key /
# x-goog-api-key 由本代理按登记的 auth style 重写 —— 入站的这三个头携带的是
# 会话令牌,一律剥掉,真凭证只由代理注入)。
_STRIP_HEADERS = {"connection", "keep-alive", "te", "trailer", "transfer-encoding",
                  "proxy-authorization", "proxy-authenticate", "host",
                  "content-length", "accept-encoding", "authorization",
                  "x-api-key", "x-goog-api-key"}

# 上游认证形态:同一个会话令牌校验,三种注入方式(凭证隔离 §6.1 模式 A 的
# 协议扩展,收编非 OpenAI 兼容家族)。anthropic SDK 发 x-api-key;google 直连
# REST 发 x-goog-api-key;OpenAI 兼容家族维持 Authorization: Bearer。
_AUTH_STYLES = ("bearer", "x-api-key", "x-goog-api-key")

# 会话令牌的入站载体:SDK 用哪种形态发送都认(compare_digest 恒时比较)。
_TOKEN_HEADERS = ("authorization", "x-api-key", "x-goog-api-key")


class ChatProxy:
    def __init__(self, vault, session_token: str) -> None:
        self._vault = vault
        self._token = str(session_token or "")
        self._upstreams: dict[str, tuple[str, str]] = {}  # ref → (base_url, auth_style)
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # ── 登记(治理宿主管理面调用;Agent 不可达) ──────────────────────────

    def register_upstream(self, credential_ref: str, base_url: str,
                          auth_style: str = "bearer") -> None:
        url = (base_url or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("upstream 必须是 http(s) URL")
        style = (auth_style or "bearer").strip().lower()
        if style not in _AUTH_STYLES:
            raise ValueError(f"未知 auth style: {style!r}(可选 {_AUTH_STYLES})")
        with self._lock:
            self._upstreams[str(credential_ref)] = (url, style)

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

    def _session_credential(self, headers) -> str:
        """提取会话令牌:Authorization Bearer / x-api-key / x-goog-api-key 任一。

        不同 SDK 用不同头形态携带 api_key(OpenAI → Bearer,anthropic →
        x-api-key,google → x-goog-api-key);代理只认值等于会话令牌,形态
        无关 —— 同一令牌,同一校验强度。"""
        auth = headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[len("Bearer "):]
        for name in ("x-api-key", "x-goog-api-key"):
            v = headers.get(name, "")
            if v:
                return v
        return ""

    # ── 请求处理 ────────────────────────────────────────────────────────

    def _make_handler(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.0:每请求一个连接,流式(SSE)透传到连接关闭,免 chunked 编码处理
            protocol_version = "HTTP/1.0"

            def log_message(self, *args, **kwargs) -> None:
                pass  # 不记录任何内容(请求行/头可能含凭证相关元数据)

            def finish(self) -> None:
                """半关闭收尾:先 flush 并 SHUT_WR(FIN,"我写完了"),再让基类关套接字。

                直接 close 在 Windows 上偶发带 RST,把尚未读完响应的客户端打断
                (WinError 10053);先发 FIN 让客户端干净地读到响应结束。"""
                try:
                    self.wfile.flush()
                    self.connection.shutdown(2)  # SHUT_WR
                except Exception:
                    pass
                super().finish()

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
                # 请求 body 必须先读完:任何早退(401/404)若留着客户端已发的
                # body 不读就关连接,close 会带 RST(有未读数据的 socket 强制
                # 重置),客户端可能还没读完错误响应就被打断(Windows 10054)。
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                got = proxy._session_credential(self.headers)
                if not got or not hmac.compare_digest(got, proxy._token):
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
                target, style = upstream
                try:
                    secret = proxy._vault.retrieve(ref).decode("utf-8")
                except Exception:
                    self._json_reply(404, {"error": {
                        "message": "credential not available",
                        "type": "proxy_vault_error"}})
                    return
                target = target + "/" + "/".join(parts[3:])
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in _STRIP_HEADERS}
                if style == "x-api-key":
                    headers["x-api-key"] = secret      # anthropic 协议
                elif style == "x-goog-api-key":
                    headers["x-goog-api-key"] = secret  # google 直连 REST 协议
                else:
                    headers["Authorization"] = f"Bearer {secret}"  # OpenAI 兼容家族
                try:
                    import httpx

                    with httpx.Client(timeout=None, follow_redirects=False) as client:
                        with client.stream(self.command, target, headers=headers,
                                           content=body) as resp:
                            self.send_response(resp.status_code)
                            # Content-Length 必须透传:HTTP/1.0 无 chunked,客户端
                            # 靠长度或 EOF 判定响应结束。剥掉它会让非流式响应退化
                            # 为 close-delimited —— 代理线程写完立即关连接,与客户
                            # 端未读完的窗口竞态,Windows 上偶发 10053 RST。
                            for k, v in resp.headers.items():
                                if k.lower() not in _STRIP_HEADERS:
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
