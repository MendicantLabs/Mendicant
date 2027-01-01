"""Real-process tests for serve startup recovery and admin setup-token CLI."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.migrate import upgrade_database
from mendicant.db.models import ChatRun, ChatSession, Engagement, Intent
from mendicant.db.tx import run_write_tx
from tests.m1_auth_helpers import STRONG_PASSWORD, free_port

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _child_env(tmp_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("MENDICANT_SETUP_TOKEN", "MENDICANT_FIXTURE_DB", "MENDICANT_DB", "MENDICANT_DATABASE_URL"):
        env.pop(key, None)
    env["MENDICANT_DATA_DIR"] = str(tmp_dir / "data_home")
    env["MENDICANT_SECRET_KEY"] = secrets.token_hex(32)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return env


def _start_serve(db_file: Path, port: int, env: dict, log_path: Path) -> tuple[subprocess.Popen, object]:
    log_fh = open(log_path, "ab", buffering=0)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mendicant",
            "serve",
            "--db",
            str(db_file),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    return proc, log_fh


def _stop_proc(proc: subprocess.Popen, log_fh, *, sigkill: bool = False) -> None:
    try:
        if proc.poll() is None:
            proc.kill() if sigkill else proc.terminate()
        proc.wait(timeout=20)
    finally:
        log_fh.close()


async def _wait_ready(port: int, timeout_s: float = 35.0, proc=None, log_path: Path | None = None) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    url = f"http://127.0.0.1:{port}/api/ready"
    async with httpx.AsyncClient(timeout=2.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            if proc is not None and proc.poll() is not None:
                tail = log_path.read_text(errors="replace")[-4000:] if log_path and log_path.exists() else ""
                raise AssertionError(f"serve exited early rc={proc.returncode}: {tail}")
            if await _proc_dead_check_ready(url, client):
                return
            await asyncio.sleep(0.25)
    tail = log_path.read_text(errors="replace")[-4000:] if log_path and log_path.exists() else ""
    raise AssertionError(f"server on port {port} did not become ready within {timeout_s}s: {tail}")


async def _proc_dead_check_ready(url: str, client: httpx.AsyncClient) -> bool:
    try:
        r = await client.get(url)
        return r.status_code == 200 and r.json().get("ready") is True
    except Exception:
        return False


async def _seed_running_work(db_file: Path) -> dict[str, str]:
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = make_engine(url)
    ids: dict[str, str] = {}

    async def _fn(session):
        eng = Engagement(
            name="Interrupted Task",
            objective="Crash recovery integration test",
            status="running",
            mode="guided",
            scope_json={"allowed_networks": ["127.0.0.1/32"]},
            state_version=4,
            concurrency=2,
        )
        session.add(eng)
        await session.flush()
        ids["eng_id"] = eng.id
        running_i = Intent(
            engagement_id=eng.id, instruction="In-flight PoC step", status="running", attempts=1, priority=5
        )
        queued_i = Intent(
            engagement_id=eng.id, instruction="Queued later step", status="queued", attempts=0, priority=5
        )
        cs = ChatSession(kind="standalone", title="Crash chat", mode="recon", archived=False)
        session.add_all([running_i, queued_i, cs])
        await session.flush()
        ids["running_intent"] = running_i.id
        ids["queued_intent"] = queued_i.id
        cr = ChatRun(session_id=cs.id, status="running", started_at=eng.created_at)
        session.add(cr)
        await session.flush()
        ids["chat_run"] = cr.id

    try:
        await run_write_tx(make_session_factory(engine), _fn)
    finally:
        await engine.dispose()
    return ids


@pytest.mark.asyncio
async def test_serve_startup_seeds_token_and_recovers_on_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "serve.db"
    token_file = tmp_path / "setup_token.txt"
    env = _child_env(tmp_path)
    port = free_port()
    log1 = tmp_path / "serve1.log"
    proc, log_fh = _start_serve(db_file, port, env, log1)
    try:
        await _wait_ready(port, proc=proc, log_path=log1)
        assert token_file.exists(), "setup token file was not provisioned on serve boot"
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        token = token_file.read_text(encoding="utf-8").strip()
        assert len(token) >= 20

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            st = await client.get("/api/setup/status")
            assert st.status_code == 200 and st.json()["setup_required"] is True
            assert token not in st.text
            bad = await client.post("/api/setup", json={"token": "wrong-token", "password": STRONG_PASSWORD})
            assert bad.status_code == 403
            ok = await client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
            assert ok.status_code == 200, ok.text
            assert client.cookies.get("mendicant_session")
        assert not token_file.exists(), "setup token file should be removed once setup completes"
    finally:
        _stop_proc(proc, log_fh)

    ids = await _seed_running_work(db_file)
    port2 = free_port()
    log2p = tmp_path / "serve2.log"
    proc2, log2 = _start_serve(db_file, port2, env, log2p)
    try:
        await _wait_ready(port2, proc=proc2, log_path=log2p)
        assert not token_file.exists(), "setup token must not be re-minted after admin setup"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port2}", timeout=10.0) as client:
            st = await client.get("/api/setup/status")
            assert st.json()["setup_required"] is False
            login = await client.post(
                "/api/auth/login", json={"username": "admin", "password": STRONG_PASSWORD}
            )
            assert login.status_code == 200, login.text
            dash = await client.get("/api/dashboard/summary")
            assert dash.status_code == 200, dash.text

        # Inspect persisted recovery outcomes directly in SQLite via SQLAlchemy async engine.
        from sqlalchemy import text

        engine = make_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        try:
            sf = make_session_factory(engine)
            async with sf() as session:
                eng_row = (await session.execute(text("SELECT status, status_reason, state_version FROM engagements WHERE id=:i"), {"i": ids["eng_id"]})).one()
                assert eng_row[0] == "interrupted" and eng_row[1] == "process_restarted" and eng_row[2] == 5
                statuses = dict((await session.execute(text("SELECT id, status FROM intents"))).all())
                assert statuses[ids["running_intent"]] == "interrupted"
                assert statuses[ids["queued_intent"]] == "queued"
                cr_status = (await session.execute(text("SELECT status FROM chat_runs WHERE id=:i"), {"i": ids["chat_run"]})).scalar_one()
                assert cr_status == "interrupted"
        finally:
            await engine.dispose()
    finally:
        _stop_proc(proc2, log2)


def test_admin_reset_setup_token_cli_rotates_and_rejects_old(tmp_path: Path) -> None:
    db_file = tmp_path / "cli.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    upgrade_database(url)
    env = _child_env(tmp_path)

    def _reset() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "mendicant", "admin", "reset-setup-token", "--db", str(db_file), "--json"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    r1 = _reset()
    assert r1.returncode == 0, r1.stderr
    info1 = json.loads(r1.stdout)
    assert info1["ok"] is True
    token_path = Path(info1["token_file"])
    assert token_path.resolve().parent == tmp_path.resolve()
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    token1 = token_path.read_text(encoding="utf-8").strip()

    r2 = _reset()
    assert r2.returncode == 0, r2.stderr
    token2 = token_path.read_text(encoding="utf-8").strip()
    assert token2 and token2 != token1
    assert token2 not in r2.stdout and token1 not in r2.stdout

    port = free_port()
    logcp = tmp_path / "serve_cli.log"
    proc, log_fh = _start_serve(db_file, port, env, logcp)
    try:
        asyncio.run(_wait_ready(port, proc=proc, log_path=logcp))
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            bad_old = client.post("/api/setup", json={"token": token1, "password": STRONG_PASSWORD})
            assert bad_old.status_code == 403
            good_new = client.post("/api/setup", json={"token": token2, "password": STRONG_PASSWORD})
            assert good_new.status_code == 200, good_new.text
            # Existing admin: reset is refused safely and never touches session/auth tables.
            r3 = _reset()
            assert r3.returncode == 1, r3.stdout
            assert token2 not in r3.stdout and token2 not in r3.stderr
            me = client.get("/api/auth/me")
            assert me.status_code == 200
    finally:
        _stop_proc(proc, log_fh)
