"""In-process request rate limiting utilities."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import HTTPException, Request, status

# This state is local to one process; multi-worker deployments need a shared
# store (for example Redis) or an external gateway limiter.

class InMemoryRateLimiter:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, scope: str, client_ip: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (scope, client_ip)
        with self._lock:
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= limit:
                retry_after = max(1, int(window_seconds - (now - events[0])))
                return False, retry_after
            events.append(now)
            return True, 0

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


rate_limiter = InMemoryRateLimiter()


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def rate_limit_dependency(scope: str, limit: int, window_seconds: int) -> Callable:
    def dependency(request: Request) -> None:
        from app.core.config import settings

        if not settings.rate_limit_enabled:
            return
        effective_limit = limit
        if scope == "auth-login" or scope == "auth-register":
            effective_limit = settings.auth_rate_limit
            effective_window = settings.auth_rate_limit_window_seconds
        else:
            effective_limit = settings.public_rate_limit
            effective_window = settings.public_rate_limit_window_seconds
        allowed, retry_after = rate_limiter.check(
            scope,
            client_ip(request),
            effective_limit,
            effective_window,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )

    return dependency
