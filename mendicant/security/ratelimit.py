"""In-memory sliding-window and exponential lockout limiter for auth endpoints."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class _Bucket:
    attempts: deque[float] = field(default_factory=deque)
    failures: int = 0
    lock_until: float = 0.0


class AuthRateLimiter:
    """Per-IP limiter: 5 attempts/min window plus lockout after 20 failures.

    State lives in process on ``app.state.auth_rate_limiter`` and uses monotonic
    time so wall clock jumps never extend or shorten lockouts.
    """

    def __init__(self, *, max_attempts: int = 5, window_s: float = 60.0, lock_threshold: int = 20, max_lock_s: float = 900.0) -> None:
        self.max_attempts = max_attempts
        self.window_s = window_s
        self.lock_threshold = lock_threshold
        self.max_lock_s = max_lock_s
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def _evict_stale_locked(self, now: float) -> None:
        if len(self._buckets) < 8192:
            return
        stale = [
            k for k, b in self._buckets.items()
            if b.lock_until <= now and not b.attempts
        ]
        for k in stale:
            self._buckets.pop(k, None)
        while len(self._buckets) > 8192:
            self._buckets.pop(next(iter(self._buckets)))

    def _bucket(self, key: str) -> _Bucket:
        self._evict_stale_locked(time.monotonic())
        return self._buckets.setdefault(key, _Bucket())

    def _prune(self, bucket: _Bucket, now: float) -> None:
        cutoff = now - self.window_s
        while bucket.attempts and bucket.attempts[0] <= cutoff:
            bucket.attempts.popleft()

    def check(self, key: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)`` without recording an attempt."""
        now = time.monotonic()
        with self._lock:
            bucket = self._bucket(key)
            self._prune(bucket, now)
            if bucket.lock_until > now:
                return False, max(1, math.ceil(bucket.lock_until - now))
            if len(bucket.attempts) >= self.max_attempts:
                oldest = bucket.attempts[0]
                return False, max(1, math.ceil(oldest + self.window_s - now))
            return True, 0

    def record_attempt(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            bucket = self._bucket(key)
            self._prune(bucket, now)
            bucket.attempts.append(now)

    def record_failure(self, key: str) -> int:
        """Record a failed credential/token attempt and return active lock seconds."""
        now = time.monotonic()
        with self._lock:
            bucket = self._bucket(key)
            bucket.failures += 1
            if bucket.failures >= self.lock_threshold:
                over = bucket.failures - self.lock_threshold
                lock_s = min(self.max_lock_s, 30.0 * (2 ** min(over, 10)))
                bucket.lock_until = max(bucket.lock_until, now + lock_s)
                return max(1, math.ceil(bucket.lock_until - now))
            return 0

    def record_success(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)

    def reset(self, key: str | None = None) -> None:
        """Clear limiter state for tests or admin reset."""
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)
