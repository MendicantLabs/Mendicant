"""Pure ASGI security middleware: auth, CSRF, Origin, headers, body and internal auth."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from mendicant.db.models import AdminUser, AuthSession
from mendicant.db.tx import run_read_tx
from mendicant.security.passwords import hash_token
from mendicant.security.sessions import (
    COOKIE_MAX_AGE,
    SESSION_COOKIE,
    SLIDING_INTERVAL,
    as_utc,
    parse_cookies,
    secure_cookies_enabled,
    session_cookie_values,
    session_expired,
    touch_session,
)

logger = logging.getLogger("mendicant.security.middleware")

PUBLIC_PATHS = frozenset(
    {
        "/",
        "/api/health",
        "/api/ready",
        "/api/setup/status",
        "/api/setup",
        "/api/auth/setup",
        "/api/auth/login",
        "/api/openapi.json",
        "/api/docs",
        "/api/settings/public-ui",
    }
)
CSRF_EXEMPT_PATHS = frozenset({"/api/setup", "/api/auth/setup", "/api/auth/login"})
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
UPLOAD_PATH_PREFIXES = ("/api/assets/import", "/api/workspace/upload", "/api/system/restore")
DEFAULT_BODY_LIMIT = 2 * 1024 * 1024
UPLOAD_BODY_LIMIT = 50 * 1024 * 1024
INTERNAL_BODY_LIMIT = 4 * 1024 * 1024
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'"
)
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _request_headers(scope: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in scope.get("headers", ()):
        name = key.decode("latin-1").lower()
        text = value.decode("latin-1")
        if name in result:
            result[name] = result[name] + ", " + text
        else:
            result[name] = text
    return result


def _normalize_origin(origin: str) -> str:
    try:
        parts = urlsplit(origin.strip())
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return ""
    hostname = parts.hostname.lower()
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host_display if port is None or default_port else f"{host_display}:{port}"
    return f"{scheme}://{netloc}"


def _host_is_loopback(host_header: str) -> bool:
    try:
        hostname = (urlsplit(f"//{host_header}").hostname or "").lower()
    except ValueError:
        return False
    return hostname in ("localhost", "127.0.0.1", "::1")


def _host_is_ip_literal(host_header: str) -> bool:
    try:
        hostname = urlsplit(f"//{host_header}").hostname or ""
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def _non_loopback_published_bind() -> bool:
    value = os.environ.get("MENDICANT_BIND_HOST", "").strip()
    if not value:
        return False
    try:
        return not ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _allowed_origins(scope: dict[str, Any], headers: dict[str, str]) -> set[str]:
    env_origin = os.environ.get("MENDICANT_PUBLIC_ORIGIN", "").strip()
    if env_origin:
        normalized = _normalize_origin(env_origin)
        if normalized:
            return {normalized}
    scheme = scope.get("scheme", "http")
    forwarded_proto = headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if forwarded_proto in ("http", "https"):
        scheme = forwarded_proto
    host_header = headers.get("host", "")
    allowed: set[str] = set()
    # Loopback Host origins are safe by default. For an explicitly configured
    # non-loopback Docker publish address, direct IP-literal Host origins are
    # also allowed for remote sign-in. DNS hostnames still require
    # MENDICANT_PUBLIC_ORIGIN so arbitrary Host headers cannot bypass the
    # DNS-rebinding guard.
    if host_header and (_host_is_loopback(host_header) or (_non_loopback_published_bind() and _host_is_ip_literal(host_header))):
        own = _normalize_origin(f"{scheme}://{host_header}")
        if own:
            allowed.add(own)
    server = scope.get("server") or ("127.0.0.1", 80)
    port = server[1] or (443 if scheme == "https" else 80)
    for loop_scheme in ("http", "https"):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            for candidate_port in ({port} if loop_scheme == scheme else set()) | {443 if loop_scheme == "https" else 80}:
                origin = f"{loop_scheme}://{host}:{candidate_port}"
                allowed.add(origin)
                if (loop_scheme == "http" and candidate_port == 80) or (loop_scheme == "https" and candidate_port == 443):
                    allowed.add(f"{loop_scheme}://{host}")
    return allowed


async def _lookup_session(session_factory: Any, token_hash: str) -> dict[str, Any] | None:
    async def _query(session):
        stmt = (
            select(AuthSession, AdminUser)
            .join(AdminUser, AuthSession.user_id == AdminUser.id)
            .where(AuthSession.token_hash == token_hash, AuthSession.revoked_at.is_(None))
        )
        row = (await session.execute(stmt)).first()
        if row is None:
            return None
        sess, user = row
        return {
            "token_hash": sess.token_hash,
            "csrf_secret": sess.csrf_secret,
            "user_id": user.id,
            "username": user.username,
            "user_token_version": int(user.token_version),
            "session_token_version": int(sess.token_version),
            "created_at": sess.created_at,
            "last_seen_at": sess.last_seen_at,
            "expires_at": sess.expires_at,
        }

    return await run_read_tx(session_factory, _query)


class SecurityMiddleware:
    """Outermost pure ASGI middleware protecting all non-public ``/api`` routes."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        scope.setdefault("state", {})
        headers = _request_headers(scope)
        req_id = headers.get("x-request-id", "").strip()
        correlation_id = req_id if _REQUEST_ID_RE.fullmatch(req_id) else uuid.uuid4().hex
        scope["state"]["correlation_id"] = correlation_id

        extra_response_headers: list[tuple[bytes, bytes]] = []

        async def send_secure(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                base = [
                    (b"x-request-id", correlation_id.encode("latin-1")),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode("ascii")),
                ]
                replaced = {k for k, _ in base}
                existing = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in replaced
                ]
                message = dict(message)
                message["headers"] = existing + base + list(extra_response_headers)
            await send(message)

        async def reject(status_code: int, code: str, message: str, extra: list[tuple[bytes, bytes]] | None = None) -> None:
            payload = json.dumps(
                {"error": {"code": code, "message": message, "details": {}}},
                separators=(",", ":"),
            ).encode("utf-8")
            hdrs = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ]
            if extra:
                hdrs.extend(extra)
            await send_secure({"type": "http.response.start", "status": status_code, "headers": hdrs})
            await send_secure({"type": "http.response.body", "body": payload})

        raw_path = scope.get("path", "") or ""
        root_path = scope.get("root_path", "") or ""
        if root_path and raw_path.startswith(root_path) and (
            len(raw_path) == len(root_path) or raw_path[len(root_path)] == "/"
        ):
            path = raw_path[len(root_path):] or "/"
        else:
            path = raw_path
        canonical_path = path[:-1] if path.endswith("/") and path != "/" else path
        method = (scope.get("method") or "GET").upper()
        mutating = method in MUTATING_METHODS

        # Internal machine-to-machine endpoints: bearer token only, never browser Origin.
        if path == "/internal" or path.startswith("/internal/"):
            if "origin" in headers:
                await reject(403, "origin_forbidden", "Browser Origin headers are not allowed on internal routes")
                return
            expected = os.environ.get("MENDICANT_INTERNAL_TOKEN", "")
            auth_header = headers.get("authorization", "")
            supplied = auth_header[7:] if auth_header.startswith("Bearer ") else ""
            if not expected:
                await reject(503, "internal_auth_unavailable", "Internal bearer token is not configured")
                return
            if not supplied or not hmac.compare_digest(supplied, expected):
                await reject(401, "unauthenticated", "Valid internal bearer token required")
                return

            peer_env = os.environ.get("MENDICANT_INGEST_PEER_IPS", "").strip()
            if peer_env:
                allowed_peers: set[Any] = set()
                for token_ip in peer_env.split(","):
                    token_ip = token_ip.strip()
                    if not token_ip:
                        continue
                    try:
                        allowed_peers.add(ipaddress.ip_address(token_ip))
                    except ValueError:
                        logger.warning("Ignoring invalid MENDICANT_INGEST_PEER_IPS entry")
                client_info = scope.get("client")
                raw_peer = client_info[0] if client_info else None
                try:
                    peer_addr = ipaddress.ip_address(raw_peer) if raw_peer else None
                except ValueError:
                    peer_addr = None
                if peer_addr is None or peer_addr not in allowed_peers:
                    await reject(403, "ingest_peer_forbidden", "Client IP is not allowed for internal ingest")
                    return

            internal_limit = INTERNAL_BODY_LIMIT
            if "content-length" in headers:
                try:
                    cl = int(headers["content-length"])
                except ValueError:
                    await reject(400, "invalid_content_length", "Invalid Content-Length header")
                    return
                if cl < 0:
                    await reject(400, "invalid_content_length", "Invalid Content-Length header")
                    return
                if cl > internal_limit:
                    await reject(413, "payload_too_large", "Request body exceeds the allowed size limit")
                    return
                declared = cl
            else:
                declared = -1

            if declared != 0:
                chunks: list[bytes] = []
                total = 0
                while True:
                    msg = await receive()
                    if msg["type"] == "http.disconnect":
                        return
                    if msg["type"] != "http.request":
                        continue
                    piece = msg.get("body", b"") or b""
                    total += len(piece)
                    if total > internal_limit:
                        await reject(413, "payload_too_large", "Request body exceeds the allowed size limit")
                        return
                    chunks.append(piece)
                    if not msg.get("more_body", False):
                        break
                buffered = b"".join(chunks)
                replay_done = False

                async def replay_receive() -> dict[str, Any]:
                    nonlocal replay_done
                    if not replay_done:
                        replay_done = True
                        return {"type": "http.request", "body": buffered, "more_body": False}
                    return {"type": "http.disconnect"}

                receive = replay_receive
                scope["headers"] = [
                    (k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"
                ] + [(b"content-length", str(len(buffered)).encode("ascii"))]

            await self.app(scope, receive, send_secure)
            return

        limit = (
            UPLOAD_BODY_LIMIT
            if canonical_path.startswith(UPLOAD_PATH_PREFIXES)
            else DEFAULT_BODY_LIMIT
        )
        # Content-Length body cap on /api routes before any body read.
        if path.startswith("/api") and "content-length" in headers:
            try:
                content_length = int(headers["content-length"])
            except ValueError:
                await reject(400, "invalid_content_length", "Invalid Content-Length header")
                return
            if content_length > limit or content_length < 0:
                await reject(413 if content_length > limit else 400, "payload_too_large" if content_length > limit else "invalid_content_length", "Request body exceeds the allowed size limit" if content_length > limit else "Invalid Content-Length header")
                return

        # Origin (or Referer when Origin absent) validation on every mutating /api request.
        if path.startswith("/api") and mutating:
            if "origin" in headers:
                origin = _normalize_origin(headers.get("origin", ""))
                if not origin or origin not in _allowed_origins(scope, headers):
                    await reject(403, "origin_forbidden", "Request Origin is not allowed")
                    return
            elif "referer" in headers:
                ref = _normalize_origin(headers.get("referer", ""))
                if not ref or ref not in _allowed_origins(scope, headers):
                    await reject(403, "origin_forbidden", "Request Referer origin is not allowed")
                    return

        # Enforce cumulative byte limit on streamed/chunked bodies too (no Content-Length bypass).
        if path.startswith("/api") and mutating:
            try:
                declared_len = int(headers.get("content-length", "0") or "0")
            except ValueError:
                declared_len = 0
            if "content-length" not in headers or declared_len != 0:
                chunks: list[bytes] = []
                total = 0
                disconnected = False
                while True:
                    msg = await receive()
                    if msg["type"] == "http.disconnect":
                        disconnected = True
                        break
                    if msg["type"] != "http.request":
                        continue
                    piece = msg.get("body", b"") or b""
                    total += len(piece)
                    if total > limit:
                        await reject(413, "payload_too_large", "Request body exceeds the allowed size limit")
                        return
                    chunks.append(piece)
                    if not msg.get("more_body", False):
                        break
                if disconnected:
                    return
                buffered = b"".join(chunks)
                replay_done = False

                async def replay_receive() -> dict[str, Any]:
                    nonlocal replay_done
                    if not replay_done:
                        replay_done = True
                        return {"type": "http.request", "body": buffered, "more_body": False}
                    return {"type": "http.disconnect"}

                receive = replay_receive
                scope["headers"] = [
                    (k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"
                ] + [(b"content-length", str(len(buffered)).encode("ascii"))]

        if canonical_path in PUBLIC_PATHS or not path.startswith("/api"):
            await self.app(scope, receive, send_secure)
            return

        # Authenticated non-public /api request: short read session closed before route runs.
        raw_token = parse_cookies(scope).get(SESSION_COOKIE, "")
        session_info: dict[str, Any] | None = None
        if raw_token:
            try:
                session_info = await _lookup_session(scope["app"].state.session_factory, hash_token(raw_token))
            except Exception as exc:  # noqa: BLE001 - never leak DB internals in auth response
                logger.warning("session lookup failed (%s)", type(exc).__name__)
                await reject(503, "database_not_ready", "Session store is temporarily unavailable")
                return

        if session_info is None or session_info["user_token_version"] != session_info["session_token_version"]:
            await reject(401, "unauthenticated", "Authentication required")
            return

        if session_expired(
            session_info["expires_at"],
            session_info["created_at"],
            session_info["last_seen_at"],
        ):
            await reject(401, "unauthenticated", "Authentication required")
            return

        token_hash = session_info["token_hash"]
        csrf_secret = session_info["csrf_secret"]
        scope["state"]["user"] = {
            "id": session_info["user_id"],
            "user_id": session_info["user_id"],
            "username": session_info["username"],
            "role": "admin",
            "token_version": session_info["user_token_version"],
        }
        scope["state"]["auth_session_id"] = token_hash
        scope["state"]["csrf_token"] = csrf_secret
        scope["state"]["auth_session"] = {
            "token_hash": token_hash,
            "csrf_secret": csrf_secret,
            "user_id": session_info["user_id"],
        }

        if mutating and canonical_path not in CSRF_EXEMPT_PATHS:
            header_csrf = headers.get("x-csrf-token", "")
            cookie_csrf = parse_cookies(scope).get("mendicant_csrf", "")
            if (
                not header_csrf
                or not cookie_csrf
                or not hmac.compare_digest(header_csrf, csrf_secret)
                or not hmac.compare_digest(header_csrf, cookie_csrf)
            ):
                await reject(403, "csrf_failed", "CSRF token missing or invalid")
                return

        # Sliding renewal at most once per hour via short write transaction.
        now = datetime.now(timezone.utc)
        last_activity = as_utc(session_info["last_seen_at"]) or as_utc(session_info["created_at"])
        if last_activity is not None and now is not None and (now - last_activity) >= SLIDING_INTERVAL:
            try:
                new_expiry = await touch_session(
                    scope["app"].state.session_factory,
                    token_hash,
                    now,
                    session_info["created_at"],
                )
                max_age = max(0, int((new_expiry - now).total_seconds()))
                for cookie_line in session_cookie_values(
                    raw_token,
                    csrf_secret,
                    secure=secure_cookies_enabled(scope),
                    max_age=max_age or COOKIE_MAX_AGE,
                ):
                    extra_response_headers.append((b"set-cookie", cookie_line.encode("latin-1")))
            except Exception as exc:  # noqa: BLE001 - renewal failure must not break active session
                logger.warning("session sliding renewal skipped (%s)", type(exc).__name__)

        await self.app(scope, receive, send_secure)
