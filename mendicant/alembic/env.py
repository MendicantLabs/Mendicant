"""Async Alembic environment for Mendicant (SQLite via aiosqlite (WAL))."""

from __future__ import annotations

import asyncio
import sys
import warnings
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy.exc import SAWarning

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mendicant.db.base import database_url, make_engine  # noqa: E402
from mendicant.db.models import Base  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# SQLite FTS5 creates a virtual table plus these five shadow tables. They are
# managed by raw DDL in migrations, never by SQLAlchemy ORM metadata.
_FTS_BASE_TABLES = ("facts_fts", "worker_steps_fts", "findings_fts")
_FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_docsize", "_config", "_content")


def _is_fts_name(name: str | None) -> bool:
    if not name:
        return False
    for base in _FTS_BASE_TABLES:
        if name == base or any(name == base + suffix for suffix in _FTS_SHADOW_SUFFIXES):
            return True
    return False


def include_object(object, name, type_, reflected, compare_to):  # noqa: ANN001, A002
    if type_ in ("table", "index", "trigger") and _is_fts_name(name):
        return False
    return True


def include_name(name, type_, reflected):  # noqa: ANN001
    if type_ == "table" and _is_fts_name(name):
        return False
    return True


def do_run_migrations(connection) -> None:
    # SQLite batch recreate drops and recreates referenced tables. Foreign key
    # enforcement must be OFF outside a transaction during the migration body,
    # and re-enabled afterwards followed by foreign_key_check in callers.
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Cannot correctly sort tables.*",
            category=SAWarning,
        )
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True,
            compare_server_default=True,
            include_object=include_object,
            include_name=include_name,
        )
        with context.begin_transaction():
            context.run_migrations()
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")


async def run_async_migrations() -> None:
    engine = make_engine(_url())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
            await connection.commit()
    finally:
        # A failed migration must not leave pooled connections dangling;
        # they hold the database open and block backup/restore/drop.
        await engine.dispose()


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or database_url()


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
