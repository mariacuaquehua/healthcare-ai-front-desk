"""
INC-4 — app-level rate limiting for /agents/turn.

Why here and not at the edge: the public edge with Cloud Armor (ADR-020)
is written but disabled, and the service is private (ADR-023). Until a
real public caller exists, the cost risk is a runaway client — a retry
loop, a load test pointed at the wrong URL, a stuck simulator — not a
DDoS. A token bucket in the app is enough for that, and costs nothing.

Three buckets, all checked on every turn:
- per caller phone number (when present),
- per client IP,
- one GLOBAL bucket per instance. This is the hard cost cap: it does not
  trust anything the caller sends, so spoofed IPs or rotating phone
  numbers cannot get around it. Worst case, turns/minute <=
  max_instances x global.

Known limitation (ADR-028): buckets live in memory, per Cloud Run
instance. They reset on a cold start and are not shared between
instances. A shared limiter (Redis/Memorystore) or Cloud Armor
rate-based rules are the post-MVP answer once there is public traffic.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

_MAX_KEYS = 10_000  # bound memory if many distinct IPs/phones show up


@dataclass
class _Bucket:
    tokens: float
    updated_at: float


class TokenBucketLimiter:
    """Thread-safe token buckets keyed by string. `per_minute` tokens
    refill continuously; the bucket holds at most `per_minute` tokens
    (burst size)."""

    def __init__(self, per_minute: int, clock=time.monotonic) -> None:
        self._capacity = float(per_minute)
        self._refill_per_second = per_minute / 60.0
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def try_acquire(self, key: str) -> tuple[bool, float]:
        """Returns (allowed, retry_after_seconds)."""
        if self._capacity <= 0:
            return True, 0.0  # a limit of 0 means "disabled"
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= _MAX_KEYS:
                    self._buckets.clear()
                bucket = _Bucket(tokens=self._capacity, updated_at=now)
                self._buckets[key] = bucket
            bucket.tokens = min(
                self._capacity, bucket.tokens + (now - bucket.updated_at) * self._refill_per_second
            )
            bucket.updated_at = now
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0
            return False, (1.0 - bucket.tokens) / self._refill_per_second

    def reset(self) -> None:
        """Forget every bucket (tests)."""
        with self._lock:
            self._buckets.clear()


class TurnRateLimiter:
    """Per-phone, per-IP and global limits on turns."""

    def __init__(
        self, *, per_phone: int, per_ip: int, global_per_minute: int, clock=time.monotonic
    ) -> None:
        self._phone = TokenBucketLimiter(per_phone, clock)
        self._ip = TokenBucketLimiter(per_ip, clock)
        self._global = TokenBucketLimiter(global_per_minute, clock)

    def check(self, *, client_ip: str, phone_number: str | None) -> tuple[bool, str | None, float]:
        """Returns (allowed, limit_name, retry_after_seconds). The
        global bucket is checked LAST so a caller already over their own
        limit does not consume shared capacity."""
        checks = []
        if phone_number:
            checks.append(("phone", self._phone, phone_number))
        checks.append(("ip", self._ip, client_ip))
        checks.append(("global", self._global, "global"))
        for name, limiter, key in checks:
            allowed, retry_after = limiter.try_acquire(key)
            if not allowed:
                return False, name, retry_after
        return True, None, 0.0

    def reset(self) -> None:
        """Forget every count (tests)."""
        for limiter in (self._phone, self._ip, self._global):
            limiter.reset()


_turn_rate_limiter: TurnRateLimiter | None = None


def get_turn_rate_limiter(settings) -> TurnRateLimiter:
    """Process-wide singleton, built from settings on first use."""
    global _turn_rate_limiter
    if _turn_rate_limiter is None:
        _turn_rate_limiter = TurnRateLimiter(
            per_phone=settings.rate_limit_per_phone_per_minute,
            per_ip=settings.rate_limit_per_ip_per_minute,
            global_per_minute=settings.rate_limit_global_per_minute,
        )
    return _turn_rate_limiter


def reset_turn_rate_limiter() -> None:
    """Drops the singleton (tests, or after changing limits)."""
    global _turn_rate_limiter
    _turn_rate_limiter = None
