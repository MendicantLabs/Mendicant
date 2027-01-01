"""In-memory sliding-window and decaying-strike lockout limiter for auth endpoints."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field


# Failure-strike decay calibration (F-04). A strike is added for every failed
# credential/token attempt and decays by 1 every ``strike_decay_s`` seconds of
# quiet. Decay is deliberately slower than a per-minute drip (0.2 strikes lost
# per 60s vs 1 added per 60s) so sustained slow-drip brute force still accumulates
# to lockout, while sparse failures (one every ~15 min) and an isolated typo after
# a quiet expiry decay back below the lock threshold and never re-lock indefinitely.
# A hard sliding failure window cannot satisfy both the verify-script quiet-period
# check (1000s of quiet must fully clear failure state) and the slow-drip bullet
# (1 failure/min must accumulate to the threshold), so a decaying counter is used.
STRIKE_DECAY_S = 300.0


@dataclass
class _Bucket:
    attempts: deque[float] = field(default_factory=deque)
    strike: float = 0.0
    strike_ts: float = 0.0
    lock_until: float = 0.0


class AuthRateLimiter:
    """Per-IP limiter: 5 attempts/min window plus lockout after 20 failures.

    State lives in process on ``app.state.auth_rate_limiter`` and uses monotonic
    time so wall clock jumps never extend or shorten lockouts. Failure state is a
    decaying strike counter (F-04) rather than a cumulative integer, so a locked-out
    source recovers after a quiet period instead of staying locked indefinitely.
    """

    def __init__(
        self,
        *,
        max_attempts: int = 5,
        window_s: float = 60.0,
        lock_threshold: int = 20,
        max_lock_s: float = 900.0,
        strike_decay_s: float = STRIKE_DECAY_S,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_s = window_s
        self.lock_threshold = lock_threshold
        self.max_lock_s = max_lock_s
        self.strike_decay_s = strike_decay_s
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()
        self._ops = 0

    def _decay(self, bucket: _Bucket, now: float) -> None:
        if bucket.strike_ts:
            if now > bucket.strike_ts:
                bucket.strike = max(0.0, bucket.strike - (now - bucket.strike_ts) / self.strike_decay_s)
                bucket.strike_ts = now
        else:
            bucket.strike_ts = now

    def _evict_stale(self, now: float) -> None:
        # F-04 #3: sweep fully-stale buckets periodically regardless of the total
        # dict size (the old code only swept at len >= 8192). The 8192 hard cap is
        # retained as a backstop.
        stale = [
            k for k, b in self._buckets.items()
            if b.lock_until <= now and not b.attempts and self._effective_strike(b, now) <= 0.0
        ]
        for k in stale:
            self._buckets.pop(k, None)
        if len(self._buckets) > 8192:
            for _ in range(len(self._buckets) - 8192):
                self._buckets.pop(next(iter(self._buckets)))

    @staticmethod
    def _effective_strike(b: "_Bucket", now: float) -> float:
        if b.strike_ts and now > b.strike_ts:
            return max(0.0, b.strike - (now - b.strike_ts) / STRIKE_DECAY_S)
        return b.strike

    def _touch(self) -> None:
        self._ops += 1
        if self._ops % 64 == 0:
            self._evict_stale(time.monotonic())

    def _bucket(self, key: str) -> _Bucket:
        self._touch()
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
            self._decay(bucket, now)
            self._prune(bucket, now)
            if bucket.lock_until > now:
                return False, max(1, math.ceil(bucket.lock_until - now))
            if len(bucket.attempts) >= self.max_attempts:
                return False, max(1, math.ceil(bucket.attempts[0] + self.window_s - now))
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
            self._decay(bucket, now)
            bucket.strike += 1.0
            bucket.strike_ts = now
            if bucket.strike >= self.lock_threshold:
                over = bucket.strike - self.lock_threshold
                lock_s = min(self.max_lock_s, 30.0 * (2 ** min(int(over), 10)))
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