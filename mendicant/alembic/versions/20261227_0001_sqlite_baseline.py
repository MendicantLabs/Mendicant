"""SQLite baseline: full schema and two-graph tables in one database.

Revision ID: 0001_sqlite_baseline
Revises:
Create Date: 2026-12-27

Uses the frozen 0001 MetaData snapshot (never live Base.metadata) and creates
the FTS5 index plus sync triggers on facts when SQLite includes FTS5.
"""

from __future__ import annotations

from alembic import context, op

from mendicant.alembic.baseline_0001 import build_baseline_metadata
from mendicant.alembic.fts import (
    create_facts_fts,
    drop_facts_fts,
    has_fts5,
)

revision = "0001_sqlite_baseline"
down_revision = None
branch_labels = None
depends_on = None


def _has_fts5(bind) -> bool:
    return has_fts5(bind)


def upgrade() -> None:
    bind = op.get_bind()
    if context.is_offline_mode():
        raise RuntimeError("Use online Alembic upgrade for SQLite databases")
    build_baseline_metadata().create_all(bind=bind)
    if _has_fts5(bind):
        create_facts_fts(bind)


def downgrade() -> None:
    bind = op.get_bind()
    drop_facts_fts(bind)
    build_baseline_metadata().drop_all(bind=bind)
