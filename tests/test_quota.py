"""services/quota.py 测试：RateLimiter 滑动窗口。"""
from __future__ import annotations

import time

from osint_platform.services.quota import RateLimiter, _cfg


def test_rate_limiter_allows_up_to_limit():
    rl = RateLimiter()
    now = time.time()
    for _ in range(3):
        assert rl.check("a", now, limit=3) is None
    # 第 4 次超限
    err = rl.check("a", now, limit=3)
    assert err is not None
    assert err["code"] == "rate_limit"
    assert err["retry_after"] >= 1


def test_rate_limiter_window_rolls():
    rl = RateLimiter()
    t0 = time.time()
    assert rl.check("b", t0, limit=1) is None
    assert rl.check("b", t0, limit=1) is not None
    # 窗口过后重新允许
    assert rl.check("b", t0 + 61, limit=1) is None


def test_cfg():
    assert _cfg({"platform": {"quota": {"mcp_per_minute": 10}}}) == {"mcp_per_minute": 10}
    assert _cfg({}) == {}
    assert _cfg(None) == {}
