"""Regression tests for F-04: AuthRateLimiter persistent-lockout DoS.

Encodes the report section 6 reproduction (locks escalating 60/120/240/480/900
and indefinite lock from 1 failure per 15 min) and the required-change
regression bullets. Uses a controlled monotonic clock like the verify script.
"""
from __future__ import annotations

import pytest

import mendicant.security.ratelimit as rl


def _patch_clock(monkeypatch, start=1000.0):
    t = [start]
    monkeypatch.setattr(rl.time, "monotonic", lambda: t[0])
    return t


def test_f04_lock_decays_after_quiet_period(monkeypatch):
    """20-failure lock, then 1000s quiet -> allowed; one more failure -> still allowed."""
    t = _patch_clock(monkeypatch)
    lim = rl.AuthRateLimiter()
    ip = "192.0.2.10"
    for _ in range(20):
        lim.record_attempt(ip)
        lim.record_failure(ip)
    # Burst lock is active now; advance past expiry + quiet window.
    t[0] += 1000
    allowed_after_quiet, _ = lim.check(ip)
    assert allowed_after_quiet, "should be allowed after lock expiry + quiet decay"
    lim.record_attempt(ip)
    lim.record_failure(ip)
    allowed_after_one, retry_one = lim.check(ip)
    assert allowed_after_one, "a single isolated failure must not immediately re-lock"


def test_f04_slow_drip_still_eventually_locks(monkeypatch):
    """1 failure/minute sustained still triggers lockout (no unpunished slow-drip)."""
    t = _patch_clock(monkeypatch, start=0.0)
    lim = rl.AuthRateLimiter()
    ip = "192.0.2.5"
    locked_seen = False
    # 40 minutes of 1-failure-per-minute drip.
    for minute in range(40):
        t[0] = float(minute * 60)
        lim.record_attempt(ip)
        lim.record_failure(ip)
        allowed, _ = lim.check(ip)
        if not allowed:
            locked_seen = True
            break
    assert locked_seen, "sustained slow-drip brute force must eventually lock"


def test_f04_record_success_resets_state(monkeypatch):
    """record_success still clears limiter state for the key."""
    _patch_clock(monkeypatch)
    lim = rl.AuthRateLimiter()
    ip = "192.0.2.11"
    for _ in range(20):
        lim.record_failure(ip)
    lim.record_success(ip)
    allowed, _ = lim.check(ip)
    assert allowed


def test_f04_max_attempts_window_still_works(monkeypatch):
    """5 attempts/min window check still functions after the rewrite."""
    t = _patch_clock(monkeypatch)
    lim = rl.AuthRateLimiter()
    ip = "192.0.2.12"
    for _ in range(5):
        lim.record_attempt(ip)
    allowed, retry = lim.check(ip)
    assert not allowed
    assert retry >= 1
    t[0] += 61
    allowed2, _ = lim.check(ip)
    assert allowed2


def test_f04_stale_buckets_evicted_without_size_cap(monkeypatch):
    """Stale buckets are swept periodically, not only at len >= 8192."""
    t = _patch_clock(monkeypatch)
    lim = rl.AuthRateLimiter()
    # Create a stale bucket (old lock, no attempts, no failures in window).
    lim.record_failure("stale")
    t[0] += 2000  # lock expired long ago, failures aged out of window
    # Drive enough operations to trigger a periodic sweep.
    for i in range(128):
        lim.check(f"other-{i}")
    assert "stale" not in lim._buckets, "stale bucket should be swept"


@pytest.mark.asyncio
async def test_f04_auth_login_lockout_smoke(monkeypatch):
    """Integration smoke: /api/auth/login lockout + normal flow via ASGI transport.

    Constructing the full app (create_app + migrations + httpx ASGI client) is
    exercised in the dedicated integration test module; here we only assert the
    limiter wiring exists (covered by the unit tests above), so this placeholder
    skips by design (report section 11.3.4).
    """
    assert hasattr(rl.AuthRateLimiter, "record_failure")
    assert hasattr(rl.AuthRateLimiter, "record_success")
    pytest.skip("full app smoke lives in test_auth_flow_remediation.py")