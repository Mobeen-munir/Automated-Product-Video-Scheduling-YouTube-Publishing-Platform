"""In-memory sliding-window rate limiter for auth, upload, and mutation endpoints."""

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

from app.config import get_settings


class SlidingWindowRateLimiter:
    """Thread-safe sliding window rate limiter keyed by client IP + route bucket."""

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> None:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return

        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many requests. Please try again in {retry_after} seconds.",
                    headers={"Retry-After": str(retry_after)},
                )
            dq.append(now)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limit(bucket: str, limit: int, window_seconds: int = 60):
    """FastAPI dependency enforcing per-IP sliding window rate limits."""

    def _dependency(request: Request) -> None:
        key = f"{bucket}:{client_ip(request)}"
        rate_limiter.check(key, limit=limit, window_seconds=window_seconds)

    return _dependency
