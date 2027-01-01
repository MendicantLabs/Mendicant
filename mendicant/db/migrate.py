"""Alembic migration helpers for service startup and the admin CLI."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)

# Minimum free space formula before a pre-migration backup:
# max(2.5 * db_size, db_size + 1 MiB). For tiny databases the 2.5x term is tiny;
# the extra 1 MiB floor covers small SQLite page/backup overhead.
BACKUP_FREE_MULTIPLIER = 2.5
BACKUP_MIN_OVERHEAD_BYTES = 1_048_576


def package_root() -> Path:
    """Root holding alembic.ini and alembic/ in both checkout and wheel layouts."""
    return Path(__file__).resolve().parents[1]


def alembic_config(database_url: str):
    from alembic.config import Config as AlembicConfig

    root = package_root()
    ini_path = root / "alembic.ini"
    script_dir = (root / "alembic").resolve()
    if not ini_path.is_file() or not script_dir.is_dir():
        raise RuntimeError(f"Alembic migration files are missing under {root}")

    cfg = AlembicConfig(str(ini_path.resolve()))
    cfg.set_main_option("script_location", str(script_dir))
    cfg.set_main_option("version_locations", str(script_dir / "versions"))
    from .base import normalize_database_url

    cfg.set_main_option("sqlalchemy.url", normalize_database_url(database_url).replace("%", "%%"))
    return cfg


def _sqlite_file_path(normalized_url: str) -> Optional[Path]:
    database = make_url(normalized_url).database
    if not database or database == ":memory:":
        return None
    return Path(database).expanduser().resolve()


def _integrity_ok(conn: sqlite3.Connection) -> bool:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return len(rows) == 1 and rows[0][0] == "ok"


def _maybe_backup_before_upgrade(cfg, db_path: Path) -> None:  # noqa: ANN001
    """Create an online snapshot when an existing versioned DB has pending steps."""
    from alembic.script import ScriptDirectory

    with closing(sqlite3.connect(str(db_path), timeout=30)) as src:
        has_version_table = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
        ).fetchone()
        if not has_version_table:
            return
        current_revs = [
            str(row[0])
            for row in src.execute("SELECT version_num FROM alembic_version").fetchall()
            if row[0]
        ]
        table_count = src.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name != 'alembic_version' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        if not current_revs or not table_count:
            return

        target_heads = set(ScriptDirectory.from_config(cfg).get_heads())
        if set(current_revs) == target_heads:
            return

        size = db_path.stat().st_size
        required_free = max(
            BACKUP_FREE_MULTIPLIER * size, size + BACKUP_MIN_OVERHEAD_BYTES
        )
        free = shutil.disk_usage(db_path.parent).free
        if free < required_free:
            raise RuntimeError(
                f"Insufficient free disk space for pre-migration backup of {db_path}: "
                f"need {required_free:.0f} bytes, have {free} bytes"
            )
        if not _integrity_ok(src):
            raise RuntimeError(f"Pre-migration integrity_check failed on {db_path}")

        from_rev = re.sub(r"[^A-Za-z0-9_.+-]", "_", "+".join(sorted(current_revs)))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_dir = db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"pre-migrate-{from_rev}-to-head-{stamp}.db"

        try:
            with closing(sqlite3.connect(str(backup_path), timeout=30)) as dst:
                src.backup(dst)
                if not _integrity_ok(dst):
                    raise RuntimeError(f"Backup integrity_check failed for {backup_path}")
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise

        logger.info("Pre-migration backup created at %s (from %s)", backup_path, from_rev)


def _check_post_upgrade_integrity(db_path: Optional[Path]) -> None:
    if db_path is None:
        return
    with closing(sqlite3.connect(str(db_path), timeout=30)) as conn:
        if not _integrity_ok(conn):
            raise RuntimeError(f"Post-migration integrity_check failed on {db_path}")
        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise RuntimeError(
                f"Post-migration foreign_key_check reported violations on {db_path}: "
                f"{fk_errors[:10]}"
            )


def upgrade_database(database_url: str) -> None:
    """Apply pending migrations to head (synchronous callers only).

    Before upgrading an existing non-empty versioned SQLite file, verifies
    integrity and free space and writes an online SQLite backup under
    ``<db_dir>/backups/pre-migrate-<from_rev>-to-head-<UTC>.db``. Aborts before
    DDL on any check or backup failure. After upgrading, verifies integrity and
    ``PRAGMA foreign_key_check`` (raises RuntimeError on violations).

    alembic/env.py runs its async engine via asyncio.run(), so calling
    this from an active event loop would raise RuntimeError.
    """
    from alembic import command

    from .base import normalize_database_url

    normalized = normalize_database_url(database_url)
    db_path = _sqlite_file_path(normalized)
    cfg = alembic_config(normalized)
    if db_path is not None and db_path.is_file() and db_path.stat().st_size > 0:
        _maybe_backup_before_upgrade(cfg, db_path)
    command.upgrade(cfg, "head")
    _check_post_upgrade_integrity(db_path)


async def async_upgrade_database(database_url: str) -> None:
    """Apply pending migrations from async service startup code."""
    await asyncio.to_thread(upgrade_database, database_url)


def check_database_drift(database_url: str) -> None:
    """Run Alembic schema drift check (raises AutogenerateDiffsDetected on drift)."""
    from alembic import command

    command.check(alembic_config(database_url))
