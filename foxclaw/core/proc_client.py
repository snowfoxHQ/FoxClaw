"""stdio 子进程客户端的公共关闭逻辑。"""
from __future__ import annotations


def close_stdio_client(client) -> None:
    proc = getattr(client, "_proc", None)
    if proc is None or proc.poll() is not None:
        return
    try:
        client._request("shutdown", {})
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass
