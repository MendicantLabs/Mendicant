"""Async SQLite engine and session factory (SQLAlchemy 2.0 + aiosqlite).

SQLite is the only database engine. Connections run in WAL mode with foreign
keys enforced and a bounded busy timeout so concurrent worker coroutines can
read while short write transactions commit. Run the backend in a single
process (asyncio concurrency); do not share one SQLite file across hosts.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from .models import Base

DEFAULT_POOL_MIN = 4
DEFAULT_POOL_MAX = 20
BUSY_TIMEOUT_MS = 30_000


def default_data_dir() -> Path:
    configured = os.environ.get("MENDICANT_DATA_DIR")
    directory = Path(configured).expanduser() if configured else Path.home() / ".local" / "share" / "mendicant"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    return directory.resolve()


def default_db_path() -> Path:
    configured = os.environ.get("MENDICANT_DB_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return default_data_dir() / "mendicant.db"


def normalize_database_url(url: Optional[str] = None) -> str:
    """Normalize a .db path or sqlite+aiosqlite URL. Reject non-SQLite DSNs."""
    raw = (url or "").strip()
    if not raw:
        raw = (
            os.environ.get("MENDICANT_DATABASE_URL")
            or os.environ.get("MENDICANT_DB")
            or str(default_db_path())
        )
    if "://" not in raw:
        path = Path(raw).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite+aiosqlite:///{path.as_posix()}"

    parsed = make_url(raw)
    if parsed.get_backend_name() != "sqlite":
        raise ValueError(
            f"SQLite-only build: unsupported database URL scheme {parsed.get_backend_name()!r}. "
            "Pass a .db file path or a sqlite+aiosqlite:// URL."
        )
    if parsed.get_driver_name() != "aiosqlite":
        parsed = parsed.set(drivername="sqlite+aiosqlite")
    dbname = parsed.database or ""
    if dbname and dbname != ":memory:":
        p = Path(dbname).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        parsed = parsed.set(database=p.as_posix())
    return parsed.render_as_string(hide_password=False)


def database_url() -> str:
    return normalize_database_url(None)


def _attach_sqlite_pragmas(engine: AsyncEngine) -> AsyncEngine:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            cursor.execute("PRAGMA wal_autocheckpoint=1000")
            cursor.execute("PRAGMA journal_size_limit=67108864")
        finally:
            cursor.close()

    db_path_str = engine.url.database or ""
    if db_path_str and db_path_str != ":memory:":
        db_path = Path(db_path_str)

        @event.listens_for(sync_engine, "connect")
        def _restrict_file_mode(dbapi_connection, connection_record):  # noqa: ANN001
            try:
                if db_path.exists():
                    db_path.chmod(0o600)
            except OSError:
                pass

    return engine


def make_engine(
    url: Optional[str] = None,
    pool_min_size: int = DEFAULT_POOL_MIN,
    pool_max_size: int = DEFAULT_POOL_MAX,
) -> AsyncEngine:
    """Create a SQLite async engine.

    pool_min_size/pool_max_size are accepted for caller compatibility and
    ignored for SQLite (NullPool avoids cross-task pooled connections holding
    stale SQLite read/write snapshots; open overhead is sub-millisecond).
    """
    normalized = normalize_database_url(url)
    engine = create_async_engine(
        normalized,
        poolclass=NullPool,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False, "timeout": 20.0},
    )
    return _attach_sqlite_pragmas(engine)


def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    """Create all tables from metadata (dev/tests; Alembic owns migrations)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
