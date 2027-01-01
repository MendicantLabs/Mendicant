"""In-process runner for ``mendicant serve`` (single process, workers=1)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from mendicant.api.app import create_app
from mendicant.api.lifecycle import (
    DatabaseLock,
    LockHeldError,
    SingleProcessError,
    check_single_process_env,
)
from mendicant.db.base import default_data_dir, normalize_database_url
from mendicant.db.migrate import async_upgrade_database

logger = logging.getLogger(__name__)

VALID_LOG_LEVELS = frozenset({"critical", "error", "warning", "info", "debug", "trace"})


def is_loopback_host(host: str) -> bool:
    """Return True only for localhost or loopback IP literals."""
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def fixture_database_url() -> str:
    """Fixture SQLite URL (``MENDICANT_FIXTURE_DB`` or default data dir)."""
    configured = os.environ.get("MENDICANT_FIXTURE_DB")
    path = Path(configured).expanduser() if configured else default_data_dir() / "fixture.db"
    return normalize_database_url(str(path))


def resolve_serve_database_url(db_arg: str | None, *, fixture: bool = False) -> str:
    """Resolve the serve database URL and enforce SQLite-only URLs."""
    if fixture and not db_arg:
        return fixture_database_url()
    raw = db_arg or os.environ.get("MENDICANT_DATABASE_URL") or os.environ.get("MENDICANT_DB")
    return normalize_database_url(raw)


def lock_directory_for(database_url: str) -> Path:
    """Directory holding ``.mendicant.lock`` for a normalized database URL."""
    parsed = make_url(database_url)
    dbname = parsed.database or ""
    if not dbname or dbname == ":memory:":
        return default_data_dir()
    return Path(dbname).expanduser().resolve().parent


async def _serve_async(
    database_url: str,
    *,
    host: str,
    port: int,
    log_level: str,
    fixture: bool,
    dev_local_executor: bool = False,
) -> None:
    import uvicorn

    from mendicant.db.base import make_engine, session_factory as make_sf
    from mendicant.db.seed import ensure_setup_token, recover_platform_state

    # Alembic env runs its own loop in a worker thread (async_upgrade_database),
    # so migrations complete before uvicorn binds the socket.
    await async_upgrade_database(database_url)
    app = create_app(database_url, fixture=fixture, allow_local_executor=dev_local_executor)
    # Single-instance DB lock is held by caller; safe to provision setup token and
    # interrupt crashed in-flight work without touching another live server.
    boot_engine = make_engine(database_url)
    try:
        boot_sf = make_sf(boot_engine)
        token_path = await ensure_setup_token(boot_sf)
        recovery = await recover_platform_state(boot_sf)
        if token_path is not None:
            app.state.setup_token_path = str(token_path)
        app.state.recovery_summary = recovery
        logger.info("startup recovery summary: %s", recovery)
    finally:
        await boot_engine.dispose()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        workers=1,
        log_level=log_level.lower(),
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("MENDICANT_FORWARDED_ALLOW_IPS", ""),
    )
    server = uvicorn.Server(config)

    # Uvicorn restores and re-raises captured signals on exit. Restoring these
    # idempotent handlers keeps re-raised SIGINT/SIGTERM on the clean exit-0 path.
    if threading.current_thread() is threading.main_thread():
        previous = {}

        def _graceful(signum, _frame):
            if server.should_exit and signum == signal.SIGINT:
                server.force_exit = True
            server.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, _graceful)
        try:
            await server.serve()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    else:
        await server.serve()


def run_server(
    *,
    database_url: str,
    host: str,
    port: int,
    log_level: str = "INFO",
    fixture: bool = False,
    allow_remote_bind: bool = False,
    dev_local_executor: bool = False,
) -> int:
    """Validate serve settings, acquire DB lock, migrate, and run Uvicorn."""
    if dev_local_executor:
        print(
            "DEV-ONLY WARNING: local host subprocess executor enabled (--dev-local-executor); "
            "tools run directly on this host inside task workspaces, not in Docker sandboxes.",
            file=sys.stderr,
        )
    try:
        check_single_process_env()
    except SingleProcessError as exc:
        print(f"mendicant serve: {exc}", file=sys.stderr)
        return 2

    if not (1 <= port <= 65535):
        print(f"mendicant serve: invalid port {port}; expected 1..65535", file=sys.stderr)
        return 2

    if not is_loopback_host(host):
        if not allow_remote_bind:
            print(
                f"mendicant serve: refusing to bind non-loopback host {host!r} without "
                "--allow-remote-bind. Exposing Mendicant without network controls is a "
                "security risk; pass --allow-remote-bind to override explicitly.",
                file=sys.stderr,
            )
            return 2
        print(
            f"SECURITY WARNING: binding non-loopback host {host} with --allow-remote-bind. "
            "Ensure a firewall and TLS/authenticating reverse proxy protect this port.",
            file=sys.stderr,
        )

    level = log_level.strip().lower()
    if level not in VALID_LOG_LEVELS:
        print(
            f"mendicant serve: invalid log level {log_level!r}; expected one of "
            + ", ".join(sorted(VALID_LOG_LEVELS)),
            file=sys.stderr,
        )
        return 2

    try:
        normalized_url = normalize_database_url(database_url)
    except ValueError as exc:
        print(f"mendicant serve: unsupported database URL: {exc}", file=sys.stderr)
        return 2
    except ArgumentError:
        print(
            "mendicant serve: invalid database URL syntax; pass a SQLite file path or sqlite+aiosqlite:// URL",
            file=sys.stderr,
        )
        return 2

    if fixture:
        print(
            f"Mendicant FIXTURE mode: using fixture SQLite database ({Path(make_url(normalized_url).database or '').name}); "
            "no legacy fleet or MCP processes started.",
            file=sys.stderr,
        )

    try:
        with DatabaseLock(lock_directory_for(normalized_url)):
            try:
                asyncio.run(
                    _serve_async(
                        normalized_url,
                        host=host,
                        port=port,
                        log_level=level,
                        fixture=fixture,
                        dev_local_executor=dev_local_executor,
                    )
                )
            except KeyboardInterrupt:
                return 0
            except SystemExit as exc:
                code = exc.code
                return int(code) if isinstance(code, int) else (0 if code is None else 1)
    except LockHeldError as exc:
        print(f"mendicant serve: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - clean CLI error boundary
        print(f"mendicant serve: startup failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 1
    return 0
