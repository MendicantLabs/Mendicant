"""Session lifecycle and cookie helpers for Mendicant browser auth (FR-SEC-01)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from mendicant.db.models import AuthSession
from mendicant.db.tx import run_write_tx
from mendicant.security.passwords import generate_token, hash_token

SESSION_COOKIE = "mendicant_session"
CSRF_COOKIE = "mendicant_csrf"
IDLE_TIMEOUT = timedelta(hours=12)
ABSOLUTE_TIMEOUT = timedelta(days=7)
SLIDING_INTERVAL = timedelta(hours=1)
COOKIE_MAX_AGE = int(ABSOLUTE_TIMEOUT.total_seconds())


def as_utc(value: datetime | None) -> datetime | None:
    """Normalize SQLite naive UTC datetimes and aware datetimes to aware UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def session_expiry_for(created_at: datetime, now: datetime) -> datetime:
    """Earliest of sliding 12h idle deadline and 7 day absolute cap."""
    created_utc = as_utc(created_at)
    now_utc = as_utc(now)
    assert created_utc is not None and now_utc is not None
    return min(now_utc + IDLE_TIMEOUT, created_utc + ABSOLUTE_TIMEOUT)


def session_expired(expires_at: datetime, created_at: datetime, last_seen_at: datetime | None) -> bool:
    """Return True when a session is outside idle, absolute, or stored expiry."""
    now = datetime.now(timezone.utc)
    exp_stored = as_utc(expires_at)
    exp_idle_base = as_utc(last_seen_at) or as_utc(created_at)
    exp_absolute = as_utc(created_at)
    assert exp_stored is not None and exp_idle_base is not None and exp_absolute is not None
    deadlines = (
        exp_stored,
        exp_idle_base + IDLE_TIMEOUT,
        exp_absolute + ABSOLUTE_TIMEOUT,
    )
    return any(now >= deadline for deadline in deadlines)


def secure_cookies_enabled(scope: dict[str, Any]) -> bool:
    if os.environ.get("MENDICANT_SECURE_COOKIES", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    if scope.get("scheme") == "https":
        return True
    for key, value in scope.get("headers", ()):
        if key.lower() == b"x-forwarded-proto" and value.decode("latin-1").split(",")[0].strip().lower() == "https":
            return True
    return False


def session_cookie_values(
    raw_token: str,
    csrf_token: str,
    *,
    secure: bool = False,
    max_age: int = COOKIE_MAX_AGE,
    clear: bool = False,
) -> list[str]:
    """Build Set-Cookie header strings for session and double-submit CSRF cookies."""
    suffix = "; Secure" if secure else ""
    if clear:
        return [
            f"{SESSION_COOKIE}=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; SameSite=lax{suffix}",
            f"{CSRF_COOKIE}=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=lax{suffix}",
        ]
    return [
        f"{SESSION_COOKIE}={raw_token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=lax{suffix}",
        f"{CSRF_COOKIE}={csrf_token}; Path=/; Max-Age={max_age}; SameSite=lax{suffix}",
    ]


def parse_cookies(scope: dict[str, Any]) -> dict[str, str]:
    """Parse request Cookie headers without dropping opaque token characters."""
    raw_parts: list[str] = []
    for key, value in scope.get("headers", ()):
        if key.lower() == b"cookie":
            raw_parts.append(value.decode("latin-1"))
    cookies: dict[str, str] = {}
    for chunk in ";".join(raw_parts).split(";"):
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def build_session_orm(user_id: int, token_version: int, now: datetime, remote_ip: str | None) -> tuple[AuthSession, str, str]:
    """Construct a new AuthSession row plus its raw cookie token and CSRF secret."""
    raw_token = generate_token(32)
    csrf_secret = generate_token(32)
    created_utc = as_utc(now) or datetime.now(timezone.utc)
    expires_at = session_expiry_for(created_utc, created_utc)
    row = AuthSession(
        token_hash=hash_token(raw_token),
        user_id=user_id,
        csrf_secret=csrf_secret,
        token_version=token_version,
        created_at=created_utc,
        expires_at=expires_at,
        last_seen_at=created_utc,
        remote_ip=(remote_ip[:64] if remote_ip else None),
    )
    return row, raw_token, csrf_secret


async def touch_session(session_factory: Any, token_hash: str, now: datetime, created_at: datetime) -> datetime:
    """Persist sliding renewal once per interval and return new expires_at."""
    new_expiry = session_expiry_for(created_at, now)

    async def _update(session):
        from sqlalchemy import update

        stmt = (
            update(AuthSession)
            .where(AuthSession.token_hash == token_hash, AuthSession.revoked_at.is_(None))
            .values(last_seen_at=now, expires_at=new_expiry)
        )
        await session.execute(stmt)
        return new_expiry

    return await run_write_tx(session_factory, _update)
