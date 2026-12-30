"""桌面网络地址判断工具。"""
from __future__ import annotations

import ipaddress
import urllib.parse


def is_loopback_url(url: str) -> bool:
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
