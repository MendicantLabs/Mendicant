"""Setup, login, logout, session info, and password change routes."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from mendicant.api.deps import client_ip, write_audit
from mendicant.api.errors import APIError, error_envelope
from mendicant.api.schemas.auth import LoginRequest, PasswordChangeRequest, SetupRequest
from mendicant.db.models import AdminUser, AppSetting, AuthSession
from mendicant.db.seed import (
    SETUP_TOKEN_EXPIRES_KEY,
    SETUP_TOKEN_HASH_KEY,
    get_data_dir_from_session_factory,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.passwords import (
    dummy_verify,
    hash_password,
    hash_token,
    validate_password_strength,
    verify_password,
)
from mendicant.security.ratelimit import AuthRateLimiter
from mendicant.security.sessions import (
    COOKIE_MAX_AGE,
    CSRF_COOKIE,
    SESSION_COOKIE,
    build_session_orm,
    parse_cookies,
    secure_cookies_enabled,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_limiter(request: Request) -> AuthRateLimiter:
    limiter = getattr(request.app.state, "auth_rate_limiter", None)
    if limiter is None:
        limiter = AuthRateLimiter()
        request.app.state.auth_rate_limiter = limiter
    return limiter


def _session_factory(request: Request):
    return request.app.state.session_factory


def _apply_auth_cookies(response: Response, raw_token: str, csrf_token: str, request: Request) -> None:
    secure = secure_cookies_enabled(request.scope)
    response.set_cookie(
        SESSION_COOKIE,
        raw_token,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf_token,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=False,
        samesite="lax",
        secure=secure,
    )


def _apply_auth_cookies_json(response: JSONResponse, raw_token: str, csrf_token: str, request: Request) -> None:
    _apply_auth_cookies(response, raw_token, csrf_token, request)


def _rate_limited_response(retry_after: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content=error_envelope("rate_limited", "Too many authentication attempts; try again later"),
        headers={"Retry-After": str(max(1, int(retry_after)))},
    )


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


async def _setup_token_state(session_factory: Any) -> tuple[bool, bool]:
    async def _q(session):
        admin_count = int((await session.execute(select(func.count()).select_from(AdminUser))).scalar_one())
        row = await session.get(AppSetting, SETUP_TOKEN_HASH_KEY)
        exp_row = await session.get(AppSetting, SETUP_TOKEN_EXPIRES_KEY)
        token_hash = row.value_json.get("v") if row is not None and isinstance(row.value_json, dict) else None
        expires_at = _parse_iso(exp_row.value_json.get("v")) if exp_row is not None and isinstance(exp_row.value_json, dict) else None
        active_token = bool(token_hash) and expires_at is not None and expires_at > datetime.now(timezone.utc)
        return admin_count > 0, active_token

    setup_done, token_active = await run_read_tx(session_factory, _q)
    return (not setup_done), (not setup_done and token_active)


@router.get("/api/setup/status")
async def setup_status(request: Request) -> dict[str, bool]:
    setup_required, token_required = await _setup_token_state(_session_factory(request))
    return {"setup_required": setup_required, "setup_token_required": token_required}


async def _handle_setup(request: Request, body: SetupRequest) -> JSONResponse:
    sf = _session_factory(request)
    ip = client_ip(request)
    limiter = _get_limiter(request)
    allowed, retry_after = limiter.check(ip)
    if not allowed:
        return _rate_limited_response(retry_after)
    limiter.record_attempt(ip)

    supplied_token = (body.token or body.setup_token or "").strip()
    data_dir = get_data_dir_from_session_factory(sf)

    async def _precheck(session):
        admin_count = int((await session.execute(select(func.count()).select_from(AdminUser))).scalar_one())
        if admin_count > 0:
            return "already_setup"
        hash_row = await session.get(AppSetting, SETUP_TOKEN_HASH_KEY)
        exp_row = await session.get(AppSetting, SETUP_TOKEN_EXPIRES_KEY)
        stored_hash = hash_row.value_json.get("v") if hash_row is not None and isinstance(hash_row.value_json, dict) else None
        expires_at = _parse_iso(exp_row.value_json.get("v")) if exp_row is not None and isinstance(exp_row.value_json, dict) else None
        if not supplied_token or not stored_hash or expires_at is None or expires_at <= datetime.now(timezone.utc):
            return "invalid_setup_token"
        if not hmac.compare_digest(hash_token(supplied_token), str(stored_hash)):
            return "invalid_setup_token"
        return "ok"

    state = await run_read_tx(sf, _precheck)
    if state == "already_setup":
        raise APIError(409, "already_setup", "Administrator account is already configured")
    if state != "ok":
        limiter.record_failure(ip)
        raise APIError(403, "invalid_setup_token", "Invalid or expired setup token")

    try:
        validate_password_strength(body.password)
        password_hash = await asyncio.to_thread(hash_password, body.password)
    except ValueError as exc:
        raise APIError(400, "weak_password", str(exc)) from exc

    username = (body.username or "admin").strip()[:64] or "admin"
    now = datetime.now(timezone.utc)

    async def _create_admin_tx(session):
        # First statement is a WRITE so SQLite acquires its writer lock before any
        # SELECT snapshot; token rows are consumed atomically in this transaction
        # and restored by rollback if token verification below fails.
        consumed_rows = (
            await session.execute(
                delete(AppSetting)
                .where(AppSetting.key.in_([SETUP_TOKEN_HASH_KEY, SETUP_TOKEN_EXPIRES_KEY]))
                .returning(AppSetting.key, AppSetting.value_json)
            )
        ).all()
        values_map = {
            k: (vj if isinstance(vj, dict) else json.loads(vj) if isinstance(vj, str) else {})
            for k, vj in consumed_rows
        }
        admin_count = int((await session.execute(select(func.count()).select_from(AdminUser))).scalar_one())
        if admin_count > 0:
            raise APIError(409, "already_setup", "Administrator account is already configured")
        stored_hash = values_map.get(SETUP_TOKEN_HASH_KEY, {}).get("v")
        expires_at = _parse_iso(values_map.get(SETUP_TOKEN_EXPIRES_KEY, {}).get("v"))
        if (
            not supplied_token
            or not stored_hash
            or expires_at is None
            or expires_at <= now
            or not hmac.compare_digest(hash_token(supplied_token), str(stored_hash))
        ):
            raise APIError(403, "invalid_setup_token", "Invalid or expired setup token")

        user = AdminUser(id=1, username=username, password_hash=password_hash, token_version=1)
        session.add(user)
        onboarding = await session.get(AppSetting, "onboarding_complete")
        if onboarding is None:
            session.add(AppSetting(key="onboarding_complete", value_json={"v": True}, is_secret=False))
        else:
            onboarding.value_json = {"v": True}

        sess_row, raw_token, csrf_secret = build_session_orm(1, 1, now, ip)
        session.add(sess_row)
        await write_audit(
            session,
            action="setup.completed",
            actor=username,
            target_type="admin_user",
            target_id="1",
            remote_ip=ip,
            diff={"username": username},
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        return raw_token, csrf_secret

    try:
        raw_token, csrf_secret = await run_write_tx(sf, _create_admin_tx)
    except IntegrityError as exc:
        raise APIError(409, "already_setup", "Administrator account is already configured") from exc
    try:
        (data_dir / "setup_token.txt").unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not remove setup token file after setup (%s)", type(exc).__name__)
    limiter.record_success(ip)
    resp = JSONResponse(
        status_code=200,
        content={"user": {"id": 1, "username": username}, "csrf_token": csrf_secret},
    )
    _apply_auth_cookies_json(resp, raw_token, csrf_secret, request)
    return resp


@router.post("/api/setup")
async def setup_route(request: Request, body: SetupRequest = Body(...)) -> JSONResponse:
    return await _handle_setup(request, body)


@router.post("/api/auth/setup")
async def auth_setup_route(request: Request, body: SetupRequest = Body(...)) -> JSONResponse:
    return await _handle_setup(request, body)


@router.post("/api/auth/login")
async def login(request: Request, body: LoginRequest = Body(...)) -> JSONResponse:
    sf = _session_factory(request)
    ip = client_ip(request)
    limiter = _get_limiter(request)
    allowed, retry_after = limiter.check(ip)
    if not allowed:
        return _rate_limited_response(retry_after)
    limiter.record_attempt(ip)

    username = (body.username or "").strip()
    password = body.password or ""

    async def _find_user(session):
        row = (
            await session.execute(select(AdminUser).where(AdminUser.username == username))
        ).scalar_one_or_none()
        if row is None:
            return None
        return row.id, row.username, row.password_hash, int(row.token_version)

    user_info = await run_read_tx(sf, _find_user)
    if user_info is None:
        await asyncio.to_thread(dummy_verify, password)
        password_ok = False
    else:
        password_ok = await asyncio.to_thread(verify_password, user_info[2], password)

    if not password_ok or user_info is None:
        lock_s = limiter.record_failure(ip)
        async def _audit_fail(session):
            await write_audit(
                session,
                action="auth.login_failed",
                actor=username[:64] or "unknown",
                target_type="admin_user",
                remote_ip=ip,
                diff={"reason": "invalid_credentials", "locked_s": lock_s} if lock_s else {"reason": "invalid_credentials"},
                correlation_id=getattr(request.state, "correlation_id", None),
            )
        await run_write_tx(sf, _audit_fail)
        raise APIError(401, "invalid_credentials", "Invalid username or password")

    limiter.record_success(ip)
    user_id = int(user_info[0])
    now = datetime.now(timezone.utc)

    prior_raw_token = parse_cookies(request.scope).get(SESSION_COOKIE, "")

    async def _login_tx(session):
        user = await session.get(AdminUser, user_id)
        if user is None:
            raise APIError(401, "invalid_credentials", "Invalid username or password")
        if prior_raw_token:
            await session.execute(
                update(AuthSession)
                .where(AuthSession.token_hash == hash_token(prior_raw_token), AuthSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )
        sess_row, raw_token, csrf_secret = build_session_orm(user.id, int(user.token_version), now, ip)
        session.add(sess_row)
        await write_audit(
            session,
            action="auth.login_success",
            actor=user.username,
            target_type="admin_user",
            target_id=str(user.id),
            remote_ip=ip,
            diff={"username": user.username},
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        return user.username, int(user.token_version), raw_token, csrf_secret

    uname, token_version, raw_token, csrf_secret = await run_write_tx(sf, _login_tx)
    resp = JSONResponse(
        status_code=200,
        content={"user": {"id": user_id, "username": uname, "token_version": token_version}, "csrf_token": csrf_secret},
    )
    _apply_auth_cookies_json(resp, raw_token, csrf_secret, request)
    return resp


@router.post("/api/auth/logout", status_code=204)
@router.delete("/api/auth/session", status_code=204)
async def logout(request: Request) -> Response:
    sf = _session_factory(request)
    auth_sess = getattr(request.state, "auth_session", None) or {}
    token_hash = auth_sess.get("token_hash")
    if token_hash:
        now = datetime.now(timezone.utc)
        async def _revoke_tx(session):
            await session.execute(
                update(AuthSession)
                .where(AuthSession.token_hash == token_hash, AuthSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            await write_audit(
                session,
                action="auth.logout",
                actor=getattr(request.state, "user", {}).get("username", "admin"),
                remote_ip=client_ip(request),
            )
        await run_write_tx(sf, _revoke_tx)
    secure = secure_cookies_enabled(request.scope)
    resp = Response(status_code=204)
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=secure)
    resp.delete_cookie(CSRF_COOKIE, path="/", samesite="lax", secure=secure)
    return resp


@router.get("/api/auth/me")
async def auth_me(request: Request, response: Response) -> dict[str, Any]:
    sf = _session_factory(request)
    user_info = getattr(request.state, "user", {})
    auth_sess = getattr(request.state, "auth_session", {}) or {}
    token_hash = auth_sess.get("token_hash", "")
    csrf_secret = auth_sess.get("csrf_secret", "")

    async def _q(session):
        row = await session.get(AuthSession, token_hash) if token_hash else None
        return row.expires_at if row is not None else None

    expires_at = await run_read_tx(sf, _q)
    cookies = parse_cookies(request.scope)
    if cookies.get(CSRF_COOKIE) != csrf_secret and csrf_secret:
        response.set_cookie(
            CSRF_COOKIE,
            csrf_secret,
            max_age=COOKIE_MAX_AGE,
            path="/",
            httponly=False,
            samesite="lax",
            secure=secure_cookies_enabled(request.scope),
        )
    user_payload = {
        "id": user_info.get("user_id"),
        "username": user_info.get("username"),
        "token_version": user_info.get("token_version"),
    }
    return {
        "username": user_info.get("username"),
        "token_version": user_info.get("token_version"),
        "setup_complete": True,
        "csrf_token": csrf_secret,
        "user": user_payload,
        "session_expires_at": expires_at.isoformat() if expires_at else None,
    }


@router.post("/api/auth/password")
async def change_password(request: Request, body: PasswordChangeRequest = Body(...)) -> JSONResponse:
    sf = _session_factory(request)
    ip = client_ip(request)
    user_info = getattr(request.state, "user", {})
    user_id = int(user_info.get("user_id") or user_info.get("id") or 1)

    async def _get_hash(session):
        row = await session.get(AdminUser, user_id)
        return (row.password_hash, row.username, int(row.token_version)) if row is not None else None

    current_info = await run_read_tx(sf, _get_hash)
    if current_info is None or not await asyncio.to_thread(verify_password, current_info[0], body.current_password or ""):
        raise APIError(400, "current_password_invalid", "Current password is incorrect")
    try:
        validate_password_strength(body.new_password or "")
        new_hash = await asyncio.to_thread(hash_password, body.new_password)
    except ValueError as exc:
        raise APIError(400, "weak_password", str(exc)) from exc

    now = datetime.now(timezone.utc)

    async def _rotate_tx(session):
        user = await session.get(AdminUser, user_id)
        if user is None:
            raise APIError(401, "unauthenticated", "Authentication required")
        user.password_hash = new_hash
        user.token_version = int(user.token_version) + 1
        await session.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        sess_row, raw_token, csrf_secret = build_session_orm(user.id, int(user.token_version), now, ip)
        session.add(sess_row)
        await write_audit(
            session,
            action="auth.password_changed",
            actor=user.username,
            target_type="admin_user",
            target_id=str(user.id),
            remote_ip=ip,
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        return user.username, int(user.token_version), raw_token, csrf_secret

    uname, new_version, raw_token, csrf_secret = await run_write_tx(sf, _rotate_tx)
    resp = JSONResponse(
        status_code=200,
        content={"user": {"id": user_id, "username": uname, "token_version": new_version}, "csrf_token": csrf_secret},
    )
    _apply_auth_cookies_json(resp, raw_token, csrf_secret, request)
    return resp
