"""Rate limits, in memory.

They are per process: two replicas give a caller twice the budget, and a restart
clears it. What costs money has its own limit, in the database. This one is for
registration spam, guessing passwords and opening sessions in a loop, and with
one instance Redis would be a service to run for nothing.
"""

from __future__ import annotations

import ipaddress
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

from app.config import settings


class SlidingWindowLimiter:
    """Hits per key in the last so many seconds.

    Sliding, because with a fixed window the full budget fits in at 0:59 and
    again at 1:01.
    """

    def __init__(self, limit: int, window_seconds: float) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if not isinstance(window_seconds, (int, float)) or window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._checks = 0

    def _sweep(self, now: float) -> None:
        """Forget keys that went quiet, or made-up tokens would fill the memory."""
        stale = [
            key for key, hits in self._hits.items()
            if not hits or now - hits[-1] > self.window
        ]
        for key in stale:
            self._hits.pop(key, None)

    def check(self, key: str) -> tuple[bool, float]:
        """Return (allowed, seconds_until_retry)."""
        now = time.monotonic()
        self._checks += 1
        if self._checks % 256 == 0:
            self._sweep(now)
        hits = self._hits[key]

        while hits and now - hits[0] > self.window:
            hits.popleft()

        if len(hits) >= self.limit:
            return False, max(0.0, self.window - (now - hits[0]))

        hits.append(now)
        return True, 0.0

    def reset(self) -> None:
        self._hits.clear()
        self._checks = 0


def viewer_address(value: str) -> str | None:
    """The address in an edge's "address:port" header, or None if it is not one.

    CloudFront writes `203.0.113.7:46532`, and IPv6 without brackets. The port is
    always there, so the last colon is the separator: `2001:db8::1:8080` would
    parse as an address too, a new one for every connection.

    IPv6 counts by /64, which is what one subscriber usually gets.
    """
    host, sep, port = value.strip().rpartition(":")
    if not sep or not port.isdigit():
        return None
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def client_key(request: Request, *, by_token: bool = True) -> str:
    """Who to count: the token, or the address for someone without one.

    `by_token=False` is for sign-in and registration. Nobody has checked the
    token there, and a made-up one with every guess would be a new budget with
    every guess.

    The address is the one the edge wrote into `client_ip_header`, if that is
    set, and the TCP peer otherwise. The header is only to be trusted where the
    edge is the only way in (see infra/), and never `X-Forwarded-For`, which
    the client can write.
    """
    header = request.headers.get("authorization")
    if by_token and header and header.lower().startswith("bearer "):
        return f"token:{hash(header[7:])}"
    name = settings.client_ip_header
    if name:
        viewer = viewer_address(request.headers.get(name, ""))
        if viewer is not None:
            return f"ip:{viewer}"
    return f"ip:{request.client.host if request.client else 'unknown'}"


class RateLimit:
    """Dependency factory: `Depends(RateLimit(5, 60))`."""

    def __init__(self, limit: int, window_seconds: float, *, by_token: bool = True) -> None:
        self.limiter = SlidingWindowLimiter(limit, window_seconds)
        self.by_token = by_token

    async def __call__(self, request: Request) -> None:
        allowed, retry_after = self.limiter.check(client_key(request, by_token=self.by_token))
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Try again shortly.",
                headers={"Retry-After": str(int(retry_after) + 1)},
            )


# One each, so that signing in doesn't use up the budget for interviews.
login_limit = RateLimit(limit=10, window_seconds=60, by_token=False)
register_limit = RateLimit(limit=5, window_seconds=300, by_token=False)
session_create_limit = RateLimit(limit=20, window_seconds=60)
stream_limit = RateLimit(limit=30, window_seconds=60)
