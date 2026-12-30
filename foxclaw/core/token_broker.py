"""令牌/计划 Broker 的公共内存态初始化。"""
from __future__ import annotations

import threading
import time


class TokenBrokerBase:
    _DEFAULT_TTL = 300.0
    _DEFAULT_MAX_PENDING = 128

    def __init__(self, ttl: float | None = None,
                 max_pending: int | None = None, clock=time.time):
        ttl = self._DEFAULT_TTL if ttl is None else ttl
        max_pending = (self._DEFAULT_MAX_PENDING
                       if max_pending is None else max_pending)
        self.ttl = float(ttl)
        self.max_pending = max(8, int(max_pending))
        self._clock = clock
        self._items: dict = {}
        self._lock = threading.Lock()
