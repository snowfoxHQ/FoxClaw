"""受控 HTTP 执行(凭证隔离基准 §6.1 模式 A):Broker 进程内注入凭证。

凭证只在 Broker 进程内取自 Vault 并注入 Authorization;响应体若回显凭证,
替换为 [REDACTED](§6.1「返回结果不得包含原始凭证」)。错误一律抛
CredentialDenied,由 Broker 统一按默认拒绝处理。
"""
from __future__ import annotations


def execute_http(vault, grant, op: dict, resource: str, transport=None) -> dict:
    from .broker import CredentialDenied

    import httpx

    # SSRF 防线与 sentinel execute_web 同款(服务端强制,不信任调用方声明);
    # 内网/环回目标除非 op 显式 allow_local(受控管理路径),否则拒绝。
    try:
        from ..skills import ssrf_check
    except Exception:
        ssrf_check = None
    if ssrf_check is not None:
        block = ssrf_check(resource, allow_local=bool(op.get("allow_local")))
        if block:
            raise CredentialDenied(f"端点被安全策略拒绝: {block}")

    secret = vault.retrieve(grant.credential_ref).decode("utf-8")
    headers = {"User-Agent": "Foxclaw/1.0"}
    headers.update({str(k): str(v) for k, v in dict(op.get("headers") or {}).items()})
    scheme = str(op.get("auth_scheme") or "bearer")
    if scheme == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif scheme.startswith("header:"):
        headers[scheme[len("header:"):]] = secret
    try:
        json_body = op.get("json")
        with httpx.Client(transport=transport, timeout=float(op.get("timeout") or 10.0),
                          follow_redirects=False) as client:
            resp = client.request(str(op.get("method") or "GET").upper(), resource,
                                  headers=headers, params=dict(op.get("params") or {}),
                                  json=json_body if isinstance(json_body, dict) and json_body else None)
    except Exception as e:
        raise CredentialDenied(f"受控请求失败: {e}")
    body = resp.text[:2000]
    if secret and secret in body:
        body = body.replace(secret, "[REDACTED]")
    return {"decision": "OK", "status_code": resp.status_code, "body": body}
