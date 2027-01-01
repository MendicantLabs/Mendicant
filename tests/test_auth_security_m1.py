"""M1 L1-L3 tests for auth, setup token, CSRF/Origin, sessions, and middleware."""

from __future__ import annotations

import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from mendicant import __version__
from mendicant.api.app import create_app
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import AdminUser, AuditLog, AuthSession
from mendicant.db.seed import ensure_setup_token, regenerate_setup_token
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.middleware import CONTENT_SECURITY_POLICY, PUBLIC_PATHS
from mendicant.security.passwords import hash_token
from mendicant.security.ratelimit import AuthRateLimiter

from tests.m1_auth_helpers import (
    NEW_PASSWORD,
    STRONG_PASSWORD,
    TEST_SECRET_KEY,
    authed_asgi_context,
    csrf_header,
    fresh_migrated_db,
    make_asgi_client,
    run_uvicorn_server,
    url_to_db_file,
)


@pytest.fixture(autouse=True)
def _secret_env(monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", TEST_SECRET_KEY)
    monkeypatch.delenv("MENDICANT_SETUP_TOKEN", raising=False)
    monkeypatch.delenv("MENDICANT_PUBLIC_ORIGIN", raising=False)
    monkeypatch.delenv("MENDICANT_BIND_HOST", raising=False)


@pytest.mark.asyncio
async def test_setup_token_lifecycle_modes_idempotency_and_regeneration(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_SETUP_TOKEN", "custom-first-boot-setup-token-xyz-123456")
    url = await fresh_migrated_db(tmp_path)
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        p1 = await ensure_setup_token(sf)
        assert p1 == url_to_db_file(url).parent / "setup_token.txt"
        assert stat.S_IMODE(p1.stat().st_mode) == 0o600
        assert p1.read_text(encoding="utf-8").strip() == "custom-first-boot-setup-token-xyz-123456"

        # Idempotent across simulated restarts: matching hash keeps existing file token.
        p2 = await ensure_setup_token(sf)
        assert p2.read_text(encoding="utf-8").strip() == "custom-first-boot-setup-token-xyz-123456"

        # File deleted while DB hash exists -> fresh token + hash generated together.
        p2.unlink()
        p3 = await ensure_setup_token(sf)
        regenerated = p3.read_text(encoding="utf-8").strip()
        assert regenerated and regenerated != "custom-first-boot-setup-token-xyz-123456"
        assert stat.S_IMODE(p3.stat().st_mode) == 0o600

        p4 = await regenerate_setup_token(sf)
        forced = p4.read_text(encoding="utf-8").strip()
        assert forced != regenerated and stat.S_IMODE(p4.stat().st_mode) == 0o600

        # Plaintext token is never persisted inside SQLite file bytes or WAL.
        db_file = url_to_db_file(url)
        for suffix in ("", "-wal", "-shm"):
            side = Path(str(db_file) + suffix)
            if side.exists():
                assert forced.encode("utf-8") not in side.read_bytes()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_full_auth_csrf_origin_session_and_password_flow(tmp_path):
    async with authed_asgi_context(tmp_path, field="setup_token") as (app, client, url, password):
        # OpenAPI snapshot contract on live app
        openapi = (await client.get("/api/openapi.json")).json()
        assert "/api/events" in openapi["paths"] and "/api/settings/system" in openapi["paths"]

        me = await client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["username"] == "admin" and me.json()["csrf_token"]

        # Setup status now complete; setup token file unlinked.
        status = await client.get("/api/setup/status")
        assert status.json() == {"setup_required": False, "setup_token_required": False}
        token_file = url_to_db_file(url).parent / "setup_token.txt"
        assert not token_file.exists()

        # Duplicate setup is 409.
        dup = await client.post("/api/setup", json={"token": "whatever", "password": STRONG_PASSWORD})
        assert dup.status_code == 409 and dup.json()["error"]["code"] == "already_setup"

        # Cookie attributes and security headers.
        raw_session_cookie = client.cookies.get("mendicant_session")
        assert raw_session_cookie and client.cookies.get("mendicant_csrf")
        health = await client.get("/api/health")
        assert health.json() == {"status": "ok", "version": __version__}
        assert health.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert health.headers["x-content-type-options"] == "nosniff"
        assert health.headers["x-frame-options"] == "DENY"
        assert health.headers["referrer-policy"] == "no-referrer"
        echoed = await client.get("/api/health", headers={"X-Request-ID": "req-trace-123"})
        assert echoed.headers["x-request-id"] == "req-trace-123"

        # CSRF checks: missing header, wrong header, cookie alone, header alone all fail before route.
        no_csrf = await client.put("/api/settings/system", json={"theme": "light"})
        assert no_csrf.status_code == 403 and no_csrf.json()["error"]["code"] == "csrf_failed"
        assert no_csrf.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        bad_csrf = await client.put("/api/settings/system", json={"theme": "light"}, headers={"X-CSRF-Token": "wrong"})
        assert bad_csrf.status_code == 403 and bad_csrf.json()["error"]["code"] == "csrf_failed"
        # Header matching server secret but cookie tampered -> reject.
        csrf_val = client.cookies.get("mendicant_csrf")
        client.cookies.delete("mendicant_csrf")
        client.cookies.set("mendicant_csrf", "tampered-cookie-value", domain="localhost.local", path="/")
        mismatch_cookie = await client.put("/api/settings/system", json={"theme": "light"}, headers={"X-CSRF-Token": csrf_val})
        assert mismatch_cookie.status_code == 403
        client.cookies.delete("mendicant_csrf")
        client.cookies.set("mendicant_csrf", csrf_val or "", domain="localhost.local", path="/")
        # Cookie only without header -> reject.
        cookie_only = await client.put("/api/settings/system", json={"theme": "light"})
        assert cookie_only.status_code == 403

        ok_put = await client.put("/api/settings/system", json={"theme": "light"}, headers=csrf_header(client))
        assert ok_put.status_code == 200 and ok_put.json()["theme"] == "light"

        # Origin enforcement on authenticated mutation.
        evil_origin = await client.put(
            "/api/settings/system",
            json={"theme": "dark"},
            headers={**csrf_header(client), "Origin": "http://evil.example"},
        )
        assert evil_origin.status_code == 403 and evil_origin.json()["error"]["code"] == "origin_forbidden"
        same_origin = await client.put(
            "/api/settings/system",
            json={"theme": "dark"},
            headers={**csrf_header(client), "Origin": "http://localhost:8787"},
        )
        assert same_origin.status_code == 200

        # Body limit 2 MiB on default API routes; upload prefix allowed past 2 MiB (route now mounted; not 413).
        big_body = b"x" * (2 * 1024 * 1024 + 16)
        too_big = await client.post(
            "/api/auth/password",
            content=big_body,
            headers={**csrf_header(client), "Content-Type": "application/octet-stream"},
        )
        assert too_big.status_code == 413
        upload_pass = await client.post(
            "/api/assets/import",
            content=big_body,
            headers={**csrf_header(client), "Content-Type": "application/octet-stream"},
        )
        assert upload_pass.status_code != 413

        # Concurrent second browser session for revocation checks.
        login2 = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": password},
        )
        assert login2.status_code == 200
        second_cookie = login2.cookies.get("mendicant_session")

        # Change password: wrong current 400, weak new 400, right current 200 and revokes all old sessions.
        wrong_cur = await client.post(
            "/api/auth/password",
            json={"current_password": "wrong-current-password", "new_password": NEW_PASSWORD},
            headers=csrf_header(client),
        )
        assert wrong_cur.status_code == 400 and wrong_cur.json()["error"]["code"] == "current_password_invalid"
        weak_new = await client.post(
            "/api/auth/password",
            json={"current_password": password, "new_password": "short"},
            headers=csrf_header(client),
        )
        assert weak_new.status_code == 400 and weak_new.json()["error"]["code"] == "weak_password"
        changed = await client.post(
            "/api/auth/password",
            json={"current_password": password, "new_password": NEW_PASSWORD},
            headers=csrf_header(client),
        )
        assert changed.status_code == 200 and changed.json()["csrf_token"]

        for stale_cookie in (raw_session_cookie, second_cookie):
            stale_resp = await client.get(
                "/api/auth/me", headers={"Cookie": f"mendicant_session={stale_cookie}"}
            )
            assert stale_resp.status_code == 401 and stale_resp.json()["error"]["code"] == "unauthenticated"
        me_after = await client.get("/api/auth/me")
        assert me_after.status_code == 200 and me_after.json()["token_version"] == 2

        # Logout revokes and clears cookies; replaying old cookie is rejected.
        old_after_pw = client.cookies.get("mendicant_session")
        out = await client.post("/api/auth/logout", headers=csrf_header(client))
        assert out.status_code == 204
        replay = await client.get("/api/auth/me", headers={"Cookie": f"mendicant_session={old_after_pw}"})
        assert replay.status_code == 401

        # Uniform login 401 for wrong user vs wrong password.
        bad_user = await client.post("/api/auth/login", json={"username": "nobody", "password": "WrongPassword!12345"})
        bad_pw = await client.post("/api/auth/login", json={"username": "admin", "password": "WrongPassword!12345"})
        assert bad_user.status_code == bad_pw.status_code == 401
        assert bad_user.json()["error"]["code"] == bad_pw.json()["error"]["code"] == "invalid_credentials"
        assert bad_user.json()["error"]["message"] == bad_pw.json()["error"]["message"]

        good_login = await client.post("/api/auth/login", json={"username": "admin", "password": NEW_PASSWORD})
        assert good_login.status_code == 200

        # Idle timeout and absolute expiry and sliding renewal directly against DB sessions.
        engine = make_engine(url)
        sf = make_session_factory(engine)
        try:
            current_hash = hash_token(
                client.cookies.get("mendicant_session") or ""
            )

            async def _set_idle(session):
                old = datetime.now(timezone.utc) - timedelta(hours=13)
                await session.execute(
                    update(AuthSession).where(AuthSession.token_hash == current_hash).values(last_seen_at=old, expires_at=old + timedelta(hours=12))
                )
            await run_write_tx(sf, _set_idle)
            idle_rejected = await client.get("/api/auth/me")
            assert idle_rejected.status_code == 401

            relog = await client.post("/api/auth/login", json={"username": "admin", "password": NEW_PASSWORD})
            assert relog.status_code == 200
            hash2 = hash_token(
                client.cookies.get("mendicant_session") or ""
            )

            async def _set_abs_old(session):
                old = datetime.now(timezone.utc) - timedelta(days=8)
                await session.execute(
                    update(AuthSession).where(AuthSession.token_hash == hash2).values(created_at=old, last_seen_at=datetime.now(timezone.utc))
                )
            await run_write_tx(sf, _set_abs_old)
            abs_rejected = await client.get("/api/auth/me")
            assert abs_rejected.status_code == 401

            relog2 = await client.post("/api/auth/login", json={"username": "admin", "password": NEW_PASSWORD})
            assert relog2.status_code == 200
            hash3 = hash_token(
                client.cookies.get("mendicant_session") or ""
            )

            async def _set_stale_2h(session):
                two_h_ago = datetime.now(timezone.utc) - timedelta(hours=2)
                await session.execute(
                    update(AuthSession).where(AuthSession.token_hash == hash3).values(last_seen_at=two_h_ago)
                )
            await run_write_tx(sf, _set_stale_2h)
            slid = await client.get("/api/auth/me")
            assert slid.status_code == 200
            assert any("mendicant_session=" in v for v in slid.headers.get_list("set-cookie"))

            # Argon2id password hash and audit trail assertions.
            async def _rows(session):
                u = (await session.execute(select(AdminUser))).scalar_one()
                audits = (await session.execute(select(AuditLog))).scalars().all()
                return u.password_hash, [a.action for a in audits]
            pw_hash, actions = await run_read_tx(sf, _rows)
            assert pw_hash.startswith("$argon2id$")
            for expected in ("setup.completed", "auth.login_success", "auth.login_failed", "auth.logout", "auth.password_changed"):
                assert expected in actions
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_unauthenticated_openapi_matrix_and_csrf_before_routing(tmp_path):
    async with authed_asgi_context(tmp_path, ip="10.20.30.41") as (app, client, _, _):
        anon = make_asgi_client(app, ip="10.20.30.99")
        async with anon:
            openapi = app.openapi()
            checked = 0
            csrf_checked = 0
            for path, methods in openapi["paths"].items():
                if path in PUBLIC_PATHS or path.startswith("/internal"):
                    continue
                concrete = re.sub(r"\{[^}]+\}", "test-id", path)
                for method in methods:
                    if method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                        continue
                    if path == "/api/events":
                        continue
                    resp = await anon.request(method.upper(), concrete, json={})
                    assert resp.status_code == 401, f"{method} {path} -> {resp.status_code} {resp.text}"
                    assert resp.json()["error"]["code"] == "unauthenticated"
                    checked += 1
                    if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
                        with_cookies_no_csrf = await client.request(method.upper(), concrete, json={})
                        assert with_cookies_no_csrf.status_code == 403, f"{method} {path} -> {with_cookies_no_csrf.status_code}"
                        assert with_cookies_no_csrf.json()["error"]["code"] == "csrf_failed"
                        csrf_checked += 1
            assert checked > 10 and csrf_checked > 0
            assert (await anon.get("/api/events")).status_code == 401


@pytest.mark.asyncio
async def test_public_setup_guards_and_internal_bearer_and_public_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", "internal-secret-token-abcdef0123456789")
    url = await fresh_migrated_db(tmp_path)
    engine = make_engine(url)
    sf = make_session_factory(engine)
    token_path = await ensure_setup_token(sf)
    token = token_path.read_text(encoding="utf-8").strip()
    app = create_app(url)
    try:
        async with app.router.lifespan_context(app):
            client = make_asgi_client(app, base_url="http://127.0.0.1:8787")
            async with client:
                st = await client.get("/api/setup/status")
                assert st.json() == {"setup_required": True, "setup_token_required": True}
                wrong = await client.post("/api/setup", json={"token": "wrong-token", "password": STRONG_PASSWORD})
                assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "invalid_setup_token"
                bad_origin = await client.post(
                    "/api/setup",
                    json={"token": token, "password": STRONG_PASSWORD},
                    headers={"Origin": "http://evil.example"},
                )
                assert bad_origin.status_code == 403 and bad_origin.json()["error"]["code"] == "origin_forbidden"
                bad_login_origin = await client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": STRONG_PASSWORD},
                    headers={"Origin": "http://evil.example"},
                )
                assert bad_login_origin.status_code == 403
                weak = await client.post("/api/setup", json={"token": token, "password": "password123456"})
                assert weak.status_code == 400 and weak.json()["error"]["code"] == "weak_password"
                # CSRF cookie alone on login/setup is not required; Origin alone protected them.

            # Public origin env allowlist honored.
            monkeypatch.setenv("MENDICANT_PUBLIC_ORIGIN", "https://mendicant.example.com")
            client2 = make_asgi_client(app, base_url="http://127.0.0.1:8787")
            async with client2:
                ok_origin = await client2.post(
                    "/api/setup",
                    json={"username": "admin", "password": STRONG_PASSWORD, "token": token},
                    headers={"Origin": "https://mendicant.example.com"},
                )
                assert ok_origin.status_code == 200

            # Internal bearer auth rules; internal router now mounted, so a passed-middleware GET yields 405.
            async with make_asgi_client(app, base_url="http://127.0.0.1:8787") as internal_client:
                no_token = await internal_client.get("/internal/traffic/ingest")
                assert no_token.status_code == 401
                bad_tok = await internal_client.get("/internal/traffic/ingest", headers={"Authorization": "Bearer wrong"})
                assert bad_tok.status_code == 401
                with_origin = await internal_client.get(
                    "/internal/traffic/ingest",
                    headers={"Authorization": "Bearer internal-secret-token-abcdef0123456789", "Origin": "http://localhost"},
                )
                assert with_origin.status_code == 403
                ok_internal = await internal_client.get(
                    "/internal/traffic/ingest",
                    headers={"Authorization": "Bearer internal-secret-token-abcdef0123456789"},
                )
                assert ok_internal.status_code in (404, 405)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rate_limit_429_retry_after_and_lockout_before_password_verify(tmp_path, monkeypatch):
    url = await fresh_migrated_db(tmp_path)
    app = create_app(url)
    limiter = AuthRateLimiter()
    app.state.auth_rate_limiter = limiter
    async with app.router.lifespan_context(app):
        async with make_asgi_client(app, ip="198.51.100.77") as client:
            statuses = []
            for _ in range(6):
                r = await client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "WrongPassword!12345"},
                    headers={"X-Forwarded-For": f"203.0.113.{len(statuses)}"},
                )
                statuses.append(r.status_code)
            assert statuses[:5] == [401] * 5 and statuses[5] == 429
            retry = int(r.headers["Retry-After"])
            assert retry >= 1

        # Exponential lockout after 20 failures verified without invoking verify_password.
        limiter.reset()
        for i in range(20):
            limiter.record_attempt("203.0.113.55")
            lock_s = limiter.record_failure("203.0.113.55")
            if i < 19:
                assert lock_s == 0
        assert lock_s > 0 and lock_s <= 900
        allowed, retry_after = limiter.check("203.0.113.55")
        assert not allowed and retry_after > 0

        async def _boom_verify(*args, **kwargs):
            raise AssertionError("verify_password must not run during active lockout")

        monkeypatch.setattr("mendicant.api.routers.auth.verify_password", _boom_verify)
        # Manually insert a user row so lookup finds a user before verify would run.
        async def _add_user(session):
            session.add(AdminUser(id=1, username="admin", password_hash="$argon2id$invalid", token_version=1))
        engine = make_engine(url)
        sf = make_session_factory(engine)
        await run_write_tx(sf, _add_user)
        await engine.dispose()

        # Put loopback client IP into lockout via 20 recorded failures.
        for _ in range(20):
            limiter.record_failure("127.0.0.1")
        async with make_asgi_client(app, ip="127.0.0.1") as locked_client:
            resp = await locked_client.post(
                "/api/auth/login", json={"username": "admin", "password": "anything-long-enough"}
            )
            assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0
        limiter.reset()


@pytest.mark.asyncio
async def test_recover_platform_state_and_create_app_does_not_auto_recover(tmp_path):
    from mendicant.db.models import ChatRun, ChatSession, Engagement, Finding, Intent
    from mendicant.db.seed import recover_platform_state

    url = await fresh_migrated_db(tmp_path)
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        async def _seed(session):
            eng_a = Engagement(name="running task", status="running", state_version=3)
            eng_b = Engagement(name="draft task", status="draft", state_version=1)
            session.add_all([eng_a, eng_b])
            await session.flush()
            cs = ChatSession(kind="standalone", title="chat")
            cs2 = ChatSession(kind="standalone", title="chat2")
            session.add_all([cs, cs2])
            await session.flush()
            session.add_all(
                [
                    Intent(instruction="running intent", status="running", engagement_id=eng_a.id, state_version=2),
                    Intent(instruction="queued intent", status="queued", engagement_id=eng_a.id),
                    ChatRun(session_id=cs.id, status="running"),
                    ChatRun(session_id=cs2.id, status="queued", id="second-run-id"),
                    Finding(title="verified preserved", severity="high", status="verified"),
                ]
            )
        await run_write_tx(sf, _seed)

        # create_app lifespan must NOT auto-recover live shared DB state.
        app = create_app(url)
        async with app.router.lifespan_context(app):
            statuses = await run_read_tx(
                sf,
                lambda s: _collect_eng_statuses(s),
            )
            assert "running" in statuses

        counts = await recover_platform_state(sf)
        assert counts["intents"] == 1 and counts["intents_interrupted"] == 1
        assert counts["chat_runs"] == 2 and counts["engagements"] == 1

        async def _verify(session):
            intents = (await session.execute(select(Intent))).scalars().all()
            runs = (await session.execute(select(ChatRun))).scalars().all()
            engs = {e.name: e for e in (await session.execute(select(Engagement))).scalars().all()}
            finding = (await session.execute(select(Finding))).scalar_one()
            return intents, runs, engs, finding

        intents, runs, engs, finding = await run_read_tx(sf, _verify)
        by_instr = {i.instruction: i for i in intents}
        assert by_instr["running intent"].status == "interrupted"
        assert by_instr["running intent"].finished_at is not None and by_instr["running intent"].error
        assert by_instr["queued intent"].status == "queued"  # queued intents untouched
        assert all(r.status == "interrupted" and r.finished_at is not None and r.error for r in runs)
        assert engs["running task"].status == "interrupted"
        assert engs["running task"].status_reason == "process_restarted"
        assert engs["running task"].state_version == 4
        assert engs["draft task"].status == "draft"
        assert finding.status == "verified"

        again = await recover_platform_state(sf)
        assert again["intents"] == 0 and again["chat_runs"] == 0 and again["engagements"] == 0
        # Setup token regenerate refuses once an admin exists.
        await run_write_tx(sf, _make_admin)
        with pytest.raises(ValueError):
            await regenerate_setup_token(sf)
    finally:
        await engine.dispose()


async def _collect_eng_statuses(session):
    from mendicant.db.models import Engagement

    return [e.status for e in (await session.execute(select(Engagement))).scalars().all()]


async def _make_admin(session):
    session.add(AdminUser(id=1, username="admin2", password_hash="x" * 80, token_version=1))


@pytest.mark.asyncio
async def test_real_uvicorn_auth_l3_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", "l3-internal-token-abcdef012345")
    db_dir = tmp_path / "l3"
    url = await fresh_migrated_db(db_dir)
    engine = make_engine(url)
    sf = make_session_factory(engine)
    token_path = await ensure_setup_token(sf)
    setup_token = token_path.read_text(encoding="utf-8").strip()
    await engine.dispose()
    db_bytes = url_to_db_file(url).read_bytes()
    assert setup_token.encode() not in db_bytes

    async with run_uvicorn_server(url) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False) as client:
            ready = (await client.get("/api/ready")).json()
            assert ready["setup_required"] is True
            st = await client.get("/api/setup/status")
            assert st.json()["setup_required"] is True
            wrong = await client.post("/api/setup", json={"token": "nope-wrong", "password": STRONG_PASSWORD})
            assert wrong.status_code == 403 and "error" in wrong.json()
            weak = await client.post("/api/setup", json={"token": setup_token, "password": "short"})
            assert weak.status_code == 400
            good = await client.post("/api/setup", json={"token": setup_token, "username": "admin", "password": STRONG_PASSWORD})
            assert good.status_code == 200 and "mendicant_session" in good.cookies and "mendicant_csrf" in good.cookies
            assert not token_path.exists()

            # Cookie flags from real HTTP server.
            sc_headers = good.headers.get_list("set-cookie")
            assert any("mendicant_session=" in h and "HttpOnly" in h and "SameSite=lax" in h for h in sc_headers)

            me = await client.get("/api/auth/me")
            assert me.status_code == 200 and me.json()["username"] == "admin"
            headers = {"X-CSRF-Token": client.cookies.get("mendicant_csrf") or ""}
            assert (await client.put("/api/settings/system", json={"theme": "dark"}, headers=headers)).status_code == 200
            out = await client.post("/api/auth/logout", headers=headers)
            assert out.status_code == 204
            assert (await client.get("/api/auth/me")).status_code == 401
            relog = await client.post("/api/auth/login", json={"username": "admin", "password": STRONG_PASSWORD})
            assert relog.status_code == 200
            ready_after = (await client.get("/api/ready")).json()
            assert ready_after["setup_required"] is False
            # Unauthenticated sweep of non-public OpenAPI paths on real server.
            spec = (await client.get("/api/openapi.json")).json()
            fresh = httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False)
            async with fresh:
                for p in spec["paths"]:
                    if p in PUBLIC_PATHS or p == "/api/events":
                        continue
                    concrete = re.sub(r"\{[^}]+\}", "test-id", p)
                    r = await fresh.get(concrete)
                    assert r.status_code == 401, f"{p}: {r.status_code}"


@pytest.mark.asyncio
async def test_remote_signin_allows_direct_ip_for_non_loopback_publish_but_rejects_dns_rebinding(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_BIND_HOST", "127.0.0.1")
    url = await fresh_migrated_db(tmp_path, "remote-signin.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    token_path = await ensure_setup_token(sf)
    token = token_path.read_text(encoding="utf-8").strip()
    app = create_app(url)
    try:
        async with app.router.lifespan_context(app):
            async with make_asgi_client(app, base_url="http://127.0.0.1:8787") as setup_client:
                setup = await setup_client.post(
                    "/api/setup",
                    json={"username": "admin", "password": STRONG_PASSWORD, "token": token},
                    headers={"Origin": "http://127.0.0.1:8787"},
                )
                assert setup.status_code == 200

            # A loopback-only publish does not grant non-loopback IP Host origins.
            async with make_asgi_client(app, base_url="http://192.168.50.25:8787") as loop_bind_remote:
                denied = await loop_bind_remote.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": STRONG_PASSWORD},
                    headers={"Origin": "http://192.168.50.25:8787"},
                )
                assert denied.status_code == 403

            # 0.0.0.0 and other non-loopback publish addresses allow direct IP Host/Origin.
            monkeypatch.setenv("MENDICANT_BIND_HOST", "0.0.0.0")
            remote_origin = "http://192.168.50.25:8787"
            async with make_asgi_client(app, base_url=remote_origin) as remote_client:
                login = await remote_client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": STRONG_PASSWORD},
                    headers={"Origin": remote_origin},
                )
                assert login.status_code == 200, login.text
                tasks = await remote_client.get("/api/tasks")
                assert tasks.status_code == 200
                changed = await remote_client.put(
                    "/api/settings/system",
                    json={"theme": "light"},
                    headers={**csrf_header(remote_client), "Origin": remote_origin},
                )
                assert changed.status_code == 200, changed.text

            # DNS hostnames still need an explicit public origin (DNS rebinding guard).
            async with make_asgi_client(app, base_url="http://mendicant.lan:8787") as dns_client:
                dns_denied = await dns_client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": STRONG_PASSWORD},
                    headers={"Origin": "http://mendicant.lan:8787"},
                )
                assert dns_denied.status_code == 403

            monkeypatch.setenv("MENDICANT_PUBLIC_ORIGIN", "http://mendicant.lan:8787")
            async with make_asgi_client(app, base_url="http://mendicant.lan:8787") as named_client:
                named_login = await named_client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": STRONG_PASSWORD},
                    headers={"Origin": "http://mendicant.lan:8787"},
                )
                assert named_login.status_code == 200
                assert (await named_client.get("/api/tasks")).status_code == 200
    finally:
        await engine.dispose()


def test_public_origin_default_ports_are_normalized_for_browser_origin_headers():
    from mendicant.security.middleware import _normalize_origin

    assert _normalize_origin("https://Mendicant.Example.com:443") == "https://mendicant.example.com"
    assert _normalize_origin("http://mendicant.example.com:80") == "http://mendicant.example.com"
    assert _normalize_origin("http://192.168.1.50:8787") == "http://192.168.1.50:8787"
    assert _normalize_origin("https://[2001:db8::1]:443") == "https://[2001:db8::1]"
    assert _normalize_origin("https://user:pw@example.com") == ""
    assert _normalize_origin("http://example.com:99999") == ""
