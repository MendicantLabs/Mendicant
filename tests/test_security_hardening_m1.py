"""Security hardening regression tests against real Uvicorn servers and serve CLI."""

from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import delete, func, select

from mendicant.api.app import create_app
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import ActivityEvent, AdminUser, AppSetting, AuthSession
from mendicant.db.seed import ensure_setup_token
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event
from mendicant.events.sse import sse_event_stream
from mendicant.security.ratelimit import AuthRateLimiter, _Bucket
from tests.m1_auth_helpers import STRONG_PASSWORD, csrf_header, fresh_migrated_db, free_port

PROJECT_ROOT = Path(__file__).resolve().parent.parent


async def _serve_app(app, *, root_path: str = "", proxy_headers: bool = False) -> tuple[uvicorn.Server, asyncio.Task, str]:
    port = free_port()
    cfg = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        root_path=root_path,
        log_level="warning",
        proxy_headers=proxy_headers,
    )
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve(), name="test-uvicorn-hardening")
    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(timeout=2.0) as client:
        for _ in range(120):
            if server.started:
                try:
                    r = await client.get(f"{base}/api/health")
                    if r.status_code == 200:
                        return server, task, base
                except Exception:
                    pass
            await asyncio.sleep(0.05)
    server.should_exit = True
    task.cancel()
    raise AssertionError("uvicorn server failed to start")


async def _stop_uvicorn(server: uvicorn.Server, task: asyncio.Task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=10.0)
    except (TimeoutError, asyncio.CancelledError):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _boot_token(url: str) -> str:
    engine = make_engine(url)
    try:
        path = await ensure_setup_token(make_session_factory(engine))
    finally:
        await engine.dispose()
    return path.read_text(encoding="utf-8").strip()


@pytest.mark.asyncio
async def test_root_path_does_not_bypass_auth_csrf_or_public_setup(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "rp.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app, root_path="/mendicant")
    # Uvicorn prepends root_path into scope["path"]; external requests hit base paths.
    root = base
    try:
        async with httpx.AsyncClient(timeout=10.0) as anon:
            r = await anon.get(f"{root}/api/settings/system")
            assert r.status_code == 401, r.text
            put = await anon.put(
                f"{root}/api/settings/system",
                json={"theme": "dark"},
                headers={"Origin": "https://evil.example"},
            )
            assert put.status_code in (401, 403) and put.status_code != 200
            setup = await anon.post(
                f"{root}/api/setup", json={"token": token, "password": STRONG_PASSWORD}
            )
            assert setup.status_code == 200, setup.text
            assert anon.cookies.get("mendicant_session")
            ok = await anon.get(f"{root}/api/settings/system")
            assert ok.status_code == 200
    finally:
        await _stop_uvicorn(server, task)


def test_xff_spoofing_cannot_bypass_serve_rate_limit(tmp_path: Path) -> None:
    db_file = tmp_path / "xff.db"
    env = dict(os.environ)
    env["MENDICANT_DATA_DIR"] = str(tmp_path / "data_home")
    env["MENDICANT_SECRET_KEY"] = secrets.token_hex(32)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    port = free_port()
    log_path = tmp_path / "serve-xff.log"
    with open(log_path, "wb") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mendicant", "serve", "--db", str(db_file), "--port", str(port), "--log-level", "warning"],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, timeout=5.0) as client:
            for _ in range(160):
                try:
                    r = client.get("/api/ready")
                    if r.status_code == 200 and r.json().get("ready"):
                        break
                except Exception:
                    pass
                import time

                time.sleep(0.2)
            else:
                raise AssertionError("serve failed to become ready")
            token_file = tmp_path / "setup_token.txt"
            assert token_file.exists()
            token = token_file.read_text(encoding="utf-8").strip()
            setup = client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
            assert setup.status_code == 200, setup.text

        codes = []
        with httpx.Client(base_url=base, timeout=5.0) as attacker:
            for i in range(8):
                resp = attacker.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "Wrong-Password-123456"},
                    headers={"X-Forwarded-For": f"203.0.113.{10 + i}"},
                )
                codes.append(resp.status_code)
        assert codes[:5] == [401, 401, 401, 401, 401], codes
        assert len(codes) == 8 and all(c == 429 for c in codes[5:]), codes

        engine_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

        async def _check_audit():
            from sqlalchemy import text

            eng = make_engine(engine_url)
            try:
                sf = make_session_factory(eng)
                async with sf() as s:
                    ips = (await s.execute(text("SELECT DISTINCT remote_ip FROM audit_log WHERE action='auth.login_failed'"))).scalars().all()
                    assert ips == ["127.0.0.1"], ips
            finally:
                await eng.dispose()

        asyncio.run(_check_audit())
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=20)


@pytest.mark.asyncio
async def test_origin_host_rebinding_public_origin_and_referer_rules(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MENDICANT_PUBLIC_ORIGIN", raising=False)
    monkeypatch.delenv("MENDICANT_BIND_HOST", raising=False)
    url = await fresh_migrated_db(tmp_path, "orig.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app)
    try:
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
            s = await client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
            assert s.status_code == 200
            port = base.rsplit(":", 1)[1]
            csrf = csrf_header(client)
            rebinding = await client.put(
                "/api/settings/system",
                json={"theme": "light"},
                headers={**csrf, "Origin": f"http://evil.example:{port}", "Host": f"evil.example:{port}"},
            )
            assert rebinding.status_code == 403 and rebinding.json()["error"]["code"] == "origin_forbidden"
            loop_ok = await client.put(
                "/api/settings/system",
                json={"theme": "dark"},
                headers={**csrf, "Origin": f"http://127.0.0.1:{port}"},
            )
            assert loop_ok.status_code == 200, loop_ok.text
            bad_ref = await client.put(
                "/api/settings/system",
                json={"theme": "light"},
                headers={**csrf, "Referer": "https://evil.example/steal"},
            )
            assert bad_ref.status_code == 403
            good_ref = await client.put(
                "/api/settings/system",
                json={"theme": "dark"},
                headers={**csrf, "Referer": f"http://127.0.0.1:{port}/settings"},
            )
            assert good_ref.status_code == 200

            monkeypatch.setenv("MENDICANT_PUBLIC_ORIGIN", "https://mendicant.example.com")
            pub_bad = await client.put(
                "/api/settings/system",
                json={"theme": "light"},
                headers={**csrf, "Origin": f"http://127.0.0.1:{port}"},
            )
            assert pub_bad.status_code == 403
            pub_ok = await client.put(
                "/api/settings/system",
                json={"theme": "dark"},
                headers={**csrf, "Origin": "https://mendicant.example.com"},
            )
            assert pub_ok.status_code == 200
    finally:
        await _stop_uvicorn(server, task)


@pytest.mark.asyncio
async def test_concurrent_setup_never_500_and_creates_exactly_one_admin(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "race.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app)
    try:
        sf = app.state.session_factory
        for trial in range(5):
            async def _clear_admin(session):
                await session.execute(delete(AuthSession))
                await session.execute(delete(AdminUser))
                await session.execute(
                    delete(AppSetting).where(
                        AppSetting.key.in_(["setup_token_hash", "setup_token_expires_at", "onboarding_complete"])
                    )
                )

            await run_write_tx(sf, _clear_admin)
            token_path = tmp_path / "setup_token.txt"
            if token_path.exists():
                token_path.unlink()
            token = await _boot_token(url)
            app.state.auth_rate_limiter.reset()

            clients = [httpx.AsyncClient(base_url=base, timeout=10.0) for _ in range(4)]
            try:
                responses = await asyncio.gather(
                    *(c.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD}) for c in clients)
                )
                codes = sorted(r.status_code for r in responses)
                assert codes.count(200) == 1, [(r.status_code, r.text) for r in responses]
                assert all(code in (200, 409) for code in codes), codes
            finally:
                await asyncio.gather(*(c.aclose() for c in clients))

        async def _count_admins(session):
            return int((await session.execute(select(func.count()).select_from(AdminUser))).scalar_one())

        assert await run_write_tx(sf, _count_admins) == 1
    finally:
        await _stop_uvicorn(server, task)


@pytest.mark.asyncio
async def test_chunked_body_limit_trailing_slash_and_unlink_failure(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "chunk.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app)
    try:
        async def _big_chunks():
            for _ in range(12):
                yield b"a" * (256 * 1024)

        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            r = await client.post("/api/setup", content=_big_chunks(), headers={"Content-Type": "application/json"})
            assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"

        async with httpx.AsyncClient(base_url=base, timeout=20.0, follow_redirects=False) as client:
            redir = await client.post("/api/setup/", json={"token": token, "password": STRONG_PASSWORD})
            assert redir.status_code in (307, 308), (redir.status_code, redir.text)

        token_path = tmp_path / "setup_token.txt"
        assert token_path.exists()
        token_path.unlink()
        token_path.mkdir()
        (token_path / "blocker.txt").write_text("x", encoding="utf-8")
        try:
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                s = await client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
                assert s.status_code == 200 and s.json()["csrf_token"]
                assert client.cookies.get("mendicant_session")
        finally:
            shutil.rmtree(token_path, ignore_errors=True)
    finally:
        await _stop_uvicorn(server, task)


@pytest.mark.asyncio
async def test_sse_cursor_bounds_and_exact_resync_boundary(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sse.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app)
    try:
        sf = app.state.session_factory
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            s = await client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
            assert s.status_code == 200
            huge = await client.get("/api/events", headers={"Last-Event-ID": "99999999999999999999999999999"})
            assert huge.status_code == 400 and huge.json()["error"]["code"] == "invalid_last_event_id"

        async def _seed_and_trim(session):
            ids = []
            for i in range(5):
                ev = await record_event(session, "test.hardening", payload={"n": i})
                ids.append(ev.id)
            await session.flush()
            to_del = ids[:2]
            await session.execute(delete(ActivityEvent).where(ActivityEvent.id.in_(to_del)))
            remaining_min = min(ids[2:])
            return remaining_min

        min_id = await run_write_tx(sf, _seed_and_trim)
        # No missing rows between last_id = min_id - 1 and min_id -> NO resync.
        gen1 = sse_event_stream(sf, last_id=min_id - 1, explicit_cursor=True)
        first1 = await gen1.__anext__()
        await gen1.aclose()
        assert not first1.startswith("event: resync"), first1
        assert f"id: {min_id}" in first1

        # True gap: last_id = min_id - 2 leaves missing id min_id - 1 -> resync.
        assert min_id >= 3
        gen2 = sse_event_stream(sf, last_id=min_id - 2, explicit_cursor=True)
        first2 = await gen2.__anext__()
        await gen2.aclose()
        assert first2.startswith("event: resync"), first2
    finally:
        await _stop_uvicorn(server, task)


@pytest.mark.asyncio
async def test_relogin_rotates_prior_session_and_limiter_memory_bounded(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "rot.db")
    token = await _boot_token(url)
    app = create_app(url)
    server, task, base = await _serve_app(app)
    try:
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as client_a:
            s = await client_a.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
            assert s.status_code == 200
            old_token = client_a.cookies.get("mendicant_session")
            login_resp = await client_a.post("/api/auth/login", json={"username": "admin", "password": STRONG_PASSWORD})
            assert login_resp.status_code == 200
            new_token = client_a.cookies.get("mendicant_session")
            assert new_token and new_token != old_token
        async with httpx.AsyncClient(base_url=base, cookies={"mendicant_session": old_token}, timeout=10.0) as old_client:
            me_old = await old_client.get("/api/auth/me")
            assert me_old.status_code == 401
        async with httpx.AsyncClient(base_url=base, cookies={"mendicant_session": new_token}, timeout=10.0) as new_client:
            assert (await new_client.get("/api/auth/me")).status_code == 200

        limiter = AuthRateLimiter()
        now = __import__("time").monotonic()
        for i in range(9000):
            limiter._buckets[f"10.0.{i // 256}.{i % 256}"] = _Bucket()
        with limiter._lock:
            limiter._evict_stale_locked(now)
        assert len(limiter._buckets) <= 8192
    finally:
        await _stop_uvicorn(server, task)
