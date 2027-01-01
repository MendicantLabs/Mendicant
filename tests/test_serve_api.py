"""Real Uvicorn subprocess and FastAPI app tests for ``mendicant serve``."""

from __future__ import annotations

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pytest

from mendicant import __version__
from mendicant.api.app import create_app
from mendicant.db.migrate import async_upgrade_database


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _clean_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "MENDICANT_DATABASE_URL",
        "MENDICANT_DB",
        "MENDICANT_DB_PATH",
        "MENDICANT_HOST",
        "MENDICANT_PORT",
        "MENDICANT_FIXTURE_DB",
        "WEB_CONCURRENCY",
        "UVICORN_WORKERS",
        "PYTHONPATH",
    ):
        env.pop(key, None)
    env["MENDICANT_DATA_DIR"] = str(tmp_path / "default-data")
    if extra:
        env.update(extra)
    return env


class _ServerProc:
    def __init__(self, tmp_path: Path, args: list[str], env: dict[str, str], name: str) -> None:
        self.out_path = tmp_path / f"{name}.stdout.log"
        self.err_path = tmp_path / f"{name}.stderr.log"
        self._out = self.out_path.open("w", encoding="utf-8")
        self._err = self.err_path.open("w", encoding="utf-8")
        cwd = tmp_path / f"{name}-cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mendicant", "serve", *args],
            cwd=str(cwd),
            env=env,
            stdout=self._out,
            stderr=self._err,
            text=True,
        )

    def logs(self) -> str:
        return (
            f"--- stdout ---\n{self.out_path.read_text()}\n"
            f"--- stderr ---\n{self.err_path.read_text()}"
        )

    def close_logs(self) -> None:
        self._out.close()
        self._err.close()


@pytest.fixture
def launch_server(tmp_path):
    launched: list[_ServerProc] = []

    def _start(extra_args: list[str], name: str, env_extra: dict[str, str] | None = None) -> _ServerProc:
        server = _ServerProc(tmp_path, extra_args, _clean_env(tmp_path, env_extra), name)
        launched.append(server)
        return server

    yield _start

    for server in launched:
        try:
            if server.proc.poll() is None:
                server.proc.kill()
                server.proc.wait(timeout=5)
        finally:
            if not server._out.closed:
                server.close_logs()


def _wait_ready(server: _ServerProc, port: int, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/api/ready"
    while time.monotonic() < deadline:
        if server.proc.poll() is not None:
            pytest.fail(f"server exited early with {server.proc.returncode}\n{server.logs()}")
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    pytest.fail(f"server did not become ready in {timeout}s\n{server.logs()}")


def _get_json(port: int, path: str) -> tuple[int, dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _finish_and_close(server: _ServerProc, sig: int = signal.SIGTERM) -> int:
    try:
        if server.proc.poll() is None:
            server.proc.send_signal(sig)
        code = server.proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.proc.kill()
        server.proc.wait(timeout=5)
        pytest.fail(f"server did not stop within 10s after signal {sig}\n{server.logs()}")
    finally:
        server.close_logs()
    return code


def test_serve_real_uvicorn_endpoints_and_sigint(tmp_path, launch_server):
    port = _free_port()
    db_file = tmp_path / "data" / "serve.db"
    server = launch_server(
        ["--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
        "srv-main",
    )
    ready = _wait_ready(server, port)
    assert ready["status"] == "ok"
    assert ready["ready"] is True
    assert ready["database"] == "sqlite"
    assert ready["version"] == __version__ == "0.2.0a1"
    assert ready["fixture"] is False
    assert ready["setup_required"] is True

    code, health = _get_json(port, "/api/health")
    assert code == 200
    assert health == {"status": "ok", "version": __version__}

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
        assert resp.status == 200
        ctype = resp.headers.get("Content-Type", "")
        raw_root = resp.read().decode("utf-8")
    if "text/html" in ctype:
        # M3: built React SPA shell is served same-origin at / when web/dist exists.
        assert 'id="root"' in raw_root
    else:
        root = json.loads(raw_root)
        assert root["name"] == "Mendicant"
        assert root["docs"] == "/api/docs"

    code, openapi = _get_json(port, "/api/openapi.json")
    assert code == 200
    assert "/api/ready" in openapi["paths"]
    assert "/api/health" in openapi["paths"]

    # Lock file created in DB dir with 0600 permissions.
    lock_file = db_file.parent / ".mendicant.lock"
    assert lock_file.is_file()
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600

    assert _finish_and_close(server, signal.SIGINT) == 0
    assert not _port_open(port)


def test_second_server_same_db_lock_and_sigterm_exit_zero(tmp_path, launch_server):
    port1, port2 = _free_port(), _free_port()
    while port2 == port1:
        port2 = _free_port()
    db_file = tmp_path / "shared" / "shared.db"
    first = launch_server(["--port", str(port1), "--db", str(db_file)], "srv-first")
    _wait_ready(first, port1)
    second = launch_server(["--port", str(port2), "--db", str(db_file)], "srv-second")
    code = second.proc.wait(timeout=15)
    err_text = second.err_path.read_text(encoding="utf-8")
    assert code == 2, second.logs()
    assert ".mendicant.lock" in err_text
    assert "lock" in err_text.lower()
    assert "Traceback" not in err_text
    assert not _port_open(port2)
    if not second._out.closed:
        second.close_logs()

    assert _finish_and_close(first, signal.SIGTERM) == 0


def test_serve_fixture_mode_labels_fixture_and_starts_no_mcp(tmp_path, launch_server):
    port = _free_port()
    db_file = tmp_path / "fixture-mode.db"
    server = launch_server(
        ["--port", str(port), "--fixture", "--db", str(db_file)],
        "srv-fixture",
    )
    ready = _wait_ready(server, port)
    assert ready["fixture"] is True
    assert ready["status"] == "ok"
    server.proc.send_signal(signal.SIGINT)
    assert server.proc.wait(timeout=10) == 0
    err_text = server.err_path.read_text(encoding="utf-8")
    assert "FIXTURE" in err_text
    if not server._out.closed:
        server.close_logs()


@pytest.mark.parametrize("env_key,env_val", [("WEB_CONCURRENCY", "2"), ("UVICORN_WORKERS", "4")])
def test_multi_worker_env_rejected_immediately(tmp_path, launch_server, env_key, env_val):
    port = _free_port()
    db_file = tmp_path / "multi.db"
    server = launch_server(
        ["--port", str(port), "--db", str(db_file)],
        "srv-workers",
        env_extra={env_key: env_val},
    )
    code = server.proc.wait(timeout=10)
    err_text = server.err_path.read_text(encoding="utf-8")
    server.close_logs()
    assert code == 2
    assert env_key in err_text
    assert "Traceback" not in err_text
    assert not _port_open(port)


def test_non_sqlite_url_rejected_cleanly(tmp_path, launch_server):
    port = _free_port()
    server = launch_server(
        ["--port", str(port), "--db", "postgresql+asyncpg://u:p@127.0.0.1/db"],
        "srv-pg",
    )
    code = server.proc.wait(timeout=10)
    err_text = server.err_path.read_text(encoding="utf-8")
    server.close_logs()
    assert code == 2
    assert "SQLite-only" in err_text or "database URL" in err_text
    assert "Traceback" not in err_text
    assert ":p@" not in err_text
    assert not _port_open(port)


def test_non_loopback_host_rejected_without_allow_flag(tmp_path, launch_server):
    port = _free_port()
    db_file = tmp_path / "remote.db"
    server = launch_server(
        ["--host", "0.0.0.0", "--port", str(port), "--db", str(db_file)],
        "srv-remote",
    )
    code = server.proc.wait(timeout=10)
    err_text = server.err_path.read_text(encoding="utf-8")
    server.close_logs()
    assert code == 2
    assert "--allow-remote-bind" in err_text
    assert not _port_open(port)


@pytest.mark.asyncio
async def test_create_app_health_ready_and_missing_migration(tmp_path):
    # Un-migrated DB: health 200, readiness 503 (no alembic_version yet).
    raw_db = tmp_path / "raw.db"
    app = create_app(f"sqlite+aiosqlite:///{raw_db}")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        resp = await client.get("/api/ready")
        assert resp.status_code == 503
        assert resp.json()["status"] == "not_ready"
        resp = await client.get("/api/health")
        assert resp.status_code == 200

    migrated_db = tmp_path / "migrated.db"
    url = f"sqlite+aiosqlite:///{migrated_db}"
    await async_upgrade_database(url)
    app = create_app(url, fixture=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        resp = await client.get("/api/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["fixture"] is True
        assert body["database"] == "sqlite"
        assert body["setup_required"] is True


@pytest.mark.asyncio
async def test_create_app_ready_returns_503_when_db_unreachable(tmp_path):
    subdir = tmp_path / "db-subdir"
    subdir.mkdir()
    db_file = subdir / "app.db"
    await async_upgrade_database(f"sqlite+aiosqlite:///{db_file}")

    app = create_app(f"sqlite+aiosqlite:///{db_file}")
    async with app.router.lifespan_context(app):
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_file) + suffix).unlink(missing_ok=True)
        subdir.rmdir()
        subdir.write_text("replaced by regular file, open() must fail", encoding="utf-8")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            ready = await client.get("/api/ready")
            assert ready.status_code == 503
            assert ready.json()["status"] == "not_ready"
            assert ready.json()["ready"] is False
            health = await client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"
