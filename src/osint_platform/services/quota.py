"""配额与限流（MCP，GitHub 图谱独立版）。

- 每 agent 每分钟请求上限（所有 MCP 工具统一）；
- 超限返回 {error, code, retry_after}，retry_after 为秒。
"""
from __future__ import annotations

import math
import threading
from collections import deque
from typing import Optional


class RateLimiter:
    """滑动窗口：每个 key 在 window 秒内最多 limit 次。"""

    def __init__(self) -> None:
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def check(self, key: str, now: float, limit: int, window: int = 60) -> Optional[dict]:
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] >= window:
                q.popleft()
            if len(q) >= limit:
                retry = int(math.ceil(q[0] + window - now))
                return {"error": "rate limit exceeded", "code": "rate_limit",
                        "retry_after": max(1, retry)}
            q.append(now)
            return None


def _cfg(config: Optional[dict]) -> dict:
    return ((config or {}).get("platform", {}) or {}).get("quota", {}) or {}
