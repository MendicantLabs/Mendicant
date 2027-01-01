"""Shared pytest fixtures on file-backed SQLite (WAL). Zero skips.

Each test session gets its own SQLite file migrated via Alembic; tables are
cleared between tests with foreign keys temporarily disabled on the cleanup
connection so circular foreign keys never block reset.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.migrate import upgrade_database
from mendicant.db.models import Base


@pytest.fixture(scope="session")
def migrated_db_url(tmp_path_factory) -> str:
    db_path = Path(tmp_path_factory.mktemp("mendicant-sqlite")) / "suite.db"
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    upgrade_database(url)
    return url


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch, tmp_path, migrated_db_url):
    monkeypatch.setenv("MENDICANT_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("MENDICANT_DATABASE_URL", migrated_db_url)
    monkeypatch.delenv("MENDICANT_DB", raising=False)


@pytest_asyncio.fixture
async def session_factory(migrated_db_url):
    engine = make_engine(migrated_db_url)
    try:
        async with engine.connect() as conn:
            await conn.commit()
            await conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            fk_state = (
                await conn.exec_driver_sql("PRAGMA foreign_keys")
            ).scalar_one()
            assert int(fk_state) == 0
            await conn.exec_driver_sql("BEGIN")
            try:
                for table_name in sorted(Base.metadata.tables, reverse=True):
                    await conn.exec_driver_sql(f'DELETE FROM "{table_name}"')
                # Belt-and-braces reset of FTS5 virtual tables after base rows go.
                for fts_name in ("facts_fts", "worker_steps_fts"):
                    exists = (
                        await conn.exec_driver_sql(
                            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                            (fts_name,),
                        )
                    ).fetchone()
                    if exists:
                        await conn.exec_driver_sql(f'DELETE FROM "{fts_name}"')
                await conn.exec_driver_sql("COMMIT")
            except Exception:
                await conn.exec_driver_sql("ROLLBACK")
                raise
            finally:
                await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            fk_on = (
                await conn.exec_driver_sql("PRAGMA foreign_keys")
            ).scalar_one()
            assert int(fk_on) == 1
            await conn.commit()
        yield make_session_factory(engine)
    finally:
        await engine.dispose()
