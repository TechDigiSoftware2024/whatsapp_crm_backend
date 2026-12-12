"""In-memory per-key fixed-window rate limiter."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from fastapi.responses import JSONResponse


@dataclass(frozen=True)
class RateLimitOptions:
    limit: int
    window_ms: int


@dataclass(frozen=True)
class RateLimitResult:
    success: bool
    remaining: int
    reset: int  # Unix ms
    limit: int


@dataclass
class _Entry:
    count: int
    reset_at: int


_buckets: dict[str, _Entry] = {}
_LIGHT_SWEEP_EVERY = 1000
_calls_since_sweep = 0


def _sweep_expired(now_ms: int) -> None:
    expired = [k for k, v in _buckets.items() if v.reset_at <= now_ms]
    for k in expired:
        del _buckets[k]


def check_rate_limit(key: str, options: RateLimitOptions) -> RateLimitResult:
    global _calls_since_sweep
    now_ms = int(time.time() * 1000)

    _calls_since_sweep += 1
    if _calls_since_sweep >= _LIGHT_SWEEP_EVERY:
        _calls_since_sweep = 0
        _sweep_expired(now_ms)

    entry = _buckets.get(key)
    if entry is None or entry.reset_at <= now_ms:
        reset_at = now_ms + options.window_ms
        _buckets[key] = _Entry(count=1, reset_at=reset_at)
        return RateLimitResult(
            success=True,
            remaining=options.limit - 1,
            reset=reset_at,
            limit=options.limit,
        )

    if entry.count >= options.limit:
        return RateLimitResult(
            success=False,
            remaining=0,
            reset=entry.reset_at,
            limit=options.limit,
        )

    entry.count += 1
    return RateLimitResult(
        success=True,
        remaining=options.limit - entry.count,
        reset=entry.reset_at,
        limit=options.limit,
    )


def rate_limit_response(result: RateLimitResult) -> JSONResponse:
    now_ms = int(time.time() * 1000)
    retry_after = max(1, math.ceil((result.reset - now_ms) / 1000))
    return JSONResponse(
        status_code=429,
        content={
            "error": "Rate limit exceeded",
            "retry_after_seconds": retry_after,
        },
        headers={
            "Retry-After": str(retry_after),
            "X-RateLimit-Limit": str(result.limit),
            "X-RateLimit-Remaining": str(result.remaining),
            "X-RateLimit-Reset": str(math.ceil(result.reset / 1000)),
        },
    )


RATE_LIMITS = {
    "send": RateLimitOptions(limit=60, window_ms=60_000),
    "broadcast_start": RateLimitOptions(limit=5, window_ms=60_000),
    "broadcast_batch": RateLimitOptions(limit=2_000, window_ms=3_600_000),
    "react": RateLimitOptions(limit=120, window_ms=60_000),
    "marketing_upload": RateLimitOptions(limit=30, window_ms=60_000),
}


def reset_rate_limit_for_tests() -> None:
    global _calls_since_sweep
    _buckets.clear()
    _calls_since_sweep = 0
