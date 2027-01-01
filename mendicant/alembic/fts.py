"""Shared SQLite FTS5 DDL helpers for Alembic migrations."""

from __future__ import annotations


def has_fts5(bind) -> bool:  # noqa: ANN001
    rows = bind.exec_driver_sql("PRAGMA compile_options").all()
    return any("ENABLE_FTS5" in str(row[0]) for row in rows)


def drop_facts_fts(bind) -> None:  # noqa: ANN001
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS facts_au")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS facts_ad")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS facts_ai")
    bind.exec_driver_sql("DROP TABLE IF EXISTS facts_fts")


def create_facts_fts(bind, *, drop_existing: bool = False) -> None:  # noqa: ANN001
    if drop_existing:
        drop_facts_fts(bind)
    bind.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts "
        "USING fts5(fact_id UNINDEXED, engagement_id UNINDEXED, statement, summary, tokenize='unicode61')"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN "
        "INSERT INTO facts_fts(rowid, fact_id, engagement_id, statement, summary) "
        "VALUES (new.rowid, new.id, new.engagement_id, new.statement, COALESCE(new.summary, '')); END"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN "
        "DELETE FROM facts_fts WHERE rowid = old.rowid; END"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN "
        "DELETE FROM facts_fts WHERE rowid = old.rowid; "
        "INSERT INTO facts_fts(rowid, fact_id, engagement_id, statement, summary) "
        "VALUES (new.rowid, new.id, new.engagement_id, new.statement, COALESCE(new.summary, '')); END"
    )


def rebuild_facts_fts(bind) -> None:  # noqa: ANN001
    # Repopulate an FTS5 table from scratch. 'rebuild' works on standard FTS5
    # tables and rebuilds from the indexed columns of the FTS table itself.
    bind.exec_driver_sql("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")


def drop_worker_steps_fts(bind) -> None:  # noqa: ANN001
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS ws_au")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS ws_ad")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS ws_ai")
    bind.exec_driver_sql("DROP TABLE IF EXISTS worker_steps_fts")


def create_worker_steps_fts(bind, *, drop_existing: bool = False) -> None:  # noqa: ANN001
    if drop_existing:
        drop_worker_steps_fts(bind)
    bind.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS worker_steps_fts "
        "USING fts5(summary, engagement_id UNINDEXED, intent_id UNINDEXED, kind UNINDEXED, "
        "tokenize='unicode61')"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS ws_ai AFTER INSERT ON worker_steps BEGIN "
        "INSERT INTO worker_steps_fts(rowid, summary, engagement_id, intent_id, kind) "
        "VALUES (new.rowid, COALESCE(new.summary, ''), new.engagement_id, new.intent_id, new.kind); END"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS ws_ad AFTER DELETE ON worker_steps BEGIN "
        "DELETE FROM worker_steps_fts WHERE rowid = old.rowid; END"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS ws_au AFTER UPDATE ON worker_steps BEGIN "
        "DELETE FROM worker_steps_fts WHERE rowid = old.rowid; "
        "INSERT INTO worker_steps_fts(rowid, summary, engagement_id, intent_id, kind) "
        "VALUES (new.rowid, COALESCE(new.summary, ''), new.engagement_id, new.intent_id, new.kind); END"
    )
