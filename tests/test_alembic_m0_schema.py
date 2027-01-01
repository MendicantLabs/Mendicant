"""M0 Alembic migration, schema parity, and pre-migration backup tests."""

from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy import create_engine, inspect

from mendicant.alembic.baseline_0001 import build_baseline_metadata
from mendicant.db.migrate import (
    alembic_config,
    check_database_drift,
    upgrade_database,
)
from mendicant.db.models import Base

_FTS_BASES = ("facts_fts", "worker_steps_fts", "findings_fts")
_FTS_SUFFIXES = ("", "_data", "_idx", "_docsize", "_config", "_content")
_ALL_FTS_TABLES = {base + s for base in _FTS_BASES for s in _FTS_SUFFIXES}


def _url(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


def _sync_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def _norm_expr(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    while len(text) >= 2 and text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return re.sub(r"\s+", " ", text).lower()


def _schema_snapshot(db_path: Path) -> dict:
    engine = create_engine(_sync_url(db_path))
    try:
        with engine.connect() as conn:
            insp = inspect(conn)
            snapshot = {}
            for table in sorted(insp.get_table_names()):
                if table == "alembic_version" or table in _ALL_FTS_TABLES:
                    continue
                columns = {}
                for col in insp.get_columns(table):
                    columns[col["name"]] = (
                        str(col["type"]).upper(),
                        bool(col["nullable"]),
                        _norm_expr(col.get("default")),
                    )
                pk = tuple(insp.get_pk_constraint(table)["constrained_columns"] or ())
                fks = sorted(
                    (
                        tuple(fk["constrained_columns"]),
                        fk["referred_table"],
                        tuple(fk["referred_columns"]),
                        (fk.get("options") or {}).get("ondelete"),
                    )
                    for fk in insp.get_foreign_keys(table)
                )
                indexes = {}
                for idx in insp.get_indexes(table):
                    name = idx.get("name")
                    if not name or name.startswith("sqlite_autoindex"):
                        continue
                    where = (idx.get("dialect_options") or {}).get("sqlite_where")
                    indexes[name] = (
                        tuple(c for c in idx["column_names"] if c is not None),
                        bool(idx.get("unique")),
                        _norm_expr(where),
                    )
                for uq in insp.get_unique_constraints(table):
                    cols = tuple(uq["column_names"])
                    key = f"__uq__{cols}"
                    indexes[key] = (cols, True, None)
                checks = sorted(
                    _norm_expr(ck["sqltext"]) for ck in insp.get_check_constraints(table)
                )
                snapshot[table] = (columns, pk, fks, indexes, checks)
            return snapshot
    finally:
        engine.dispose()


def test_fresh_upgrade_head_check_and_drift_from_root_cwd(tmp_path, monkeypatch):
    db_file = tmp_path / "fresh.db"
    url = _url(db_file)
    monkeypatch.chdir("/")
    upgrade_database(url)
    cfg = alembic_config(url)
    command.check(cfg)
    check_database_drift(url)

    with closing(sqlite3.connect(str(db_file))) as conn:
        versions = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        assert versions == [("0010_execution_readiness",)]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in _ALL_FTS_TABLES and r[0] != "alembic_version"
        }
    assert tables == set(Base.metadata.tables)
    assert len(tables) == 49
    for required in ("mcp_servers", "custom_tools", "worker_steps", "chat_runs", "trusted_rules"):
        assert required in tables


def test_schema_parity_migrated_vs_create_all(tmp_path):
    mig_file = tmp_path / "mig.db"
    orm_file = tmp_path / "orm.db"
    upgrade_database(_url(mig_file))

    orm_engine = create_engine(_sync_url(orm_file))
    try:
        with orm_engine.begin() as conn:
            Base.metadata.create_all(conn)
    finally:
        orm_engine.dispose()

    mig_snap = _schema_snapshot(mig_file)
    orm_snap = _schema_snapshot(orm_file)
    assert set(mig_snap) == set(orm_snap)
    for table in sorted(mig_snap):
        assert mig_snap[table] == orm_snap[table], f"schema mismatch on {table}"

    # Autogenerate comparison must also report zero diffs on migrated DB.
    cfg = alembic_config(_url(mig_file))
    command.check(cfg)


def test_0010_backfills_timeout_and_supports_source_provenance(tmp_path):
    db_file = tmp_path / "execution-readiness.db"
    cfg = alembic_config(_url(db_file))
    command.upgrade(cfg, "0009_participant_routing")
    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute(
            "INSERT INTO tool_executions "
            "(id, tool_name, args, duration_ms, exit_status, blocked_by_scope) "
            "VALUES ('legacy-timeout', 'bash', '{}', 5, 'timeout', 0)"
        )
        conn.execute(
            "INSERT INTO tool_executions "
            "(id, tool_name, args, duration_ms, exit_status, blocked_by_scope) "
            "VALUES ('legacy-error', 'bash', '{}', 5, 'error', 0)"
        )
        conn.commit()

    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(str(db_file))) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_executions)")}
        assert {
            "exit_code",
            "timed_out",
            "diagnostics_json",
            "retrieval_status",
            "source_tool_execution_id",
        } <= columns
        assert conn.execute(
            "SELECT timed_out FROM tool_executions WHERE id='legacy-timeout'"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT timed_out, exit_code FROM tool_executions WHERE id='legacy-error'"
        ).fetchone() == (0, None)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO tool_executions "
            "(id, tool_name, args, duration_ms, exit_status, blocked_by_scope, "
            "retrieval_status, source_tool_execution_id, artifact_id) "
            "SELECT 'retrieval', 'read_artifact', '{}', 1, 'success', 0, "
            "'success', 'legacy-timeout', artifact_id FROM tool_executions WHERE id='legacy-timeout'"
        )
        conn.execute("DELETE FROM tool_executions WHERE id='legacy-timeout'")
        assert conn.execute(
            "SELECT source_tool_execution_id FROM tool_executions WHERE id='retrieval'"
        ).fetchone() == (None,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(cfg, "0009_participant_routing")
    with closing(sqlite3.connect(str(db_file))) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_executions)")}
        assert "source_tool_execution_id" not in columns
        assert "timed_out" not in columns


def test_0001_frozen_snapshot_has_only_baseline_tables(tmp_path):
    db_file = tmp_path / "only0001.db"
    url = _url(db_file)
    cfg = alembic_config(url)
    command.upgrade(cfg, "0001_sqlite_baseline")

    baseline_tables = set(build_baseline_metadata().tables)
    assert len(baseline_tables) == 21
    with closing(sqlite3.connect(str(db_file))) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] != "alembic_version" and r[0] not in _ALL_FTS_TABLES
        }
        assert tables == baseline_tables
        eng_cols = {r[1] for r in conn.execute("PRAGMA table_info(engagements)")}
        fact_cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
        goal_cols = {r[1] for r in conn.execute("PRAGMA table_info(goals)")}
        assert "objective" not in eng_cols
        assert "company" not in eng_cols
        assert "retracted_at" not in fact_cols
        assert "provenance" not in fact_cols
        assert "engagement_id" not in goal_cols
        assert conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall() == [("0001_sqlite_baseline",)]


def test_upgrade_database_creates_verified_backup(tmp_path):
    db_file = tmp_path / "legacy.db"
    url = _url(db_file)
    cfg = alembic_config(url)
    command.upgrade(cfg, "0001_sqlite_baseline")

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute(
            "INSERT INTO engagements (id, name, status, retention_policy) "
            "VALUES ('eng-legacy-1', 'Legacy assessment', 'active', '{}')"
        )
        conn.commit()

    upgrade_database(url)
    backup_dir = db_file.parent / "backups"
    backups = sorted(backup_dir.glob("pre-migrate-*.db"))
    assert len(backups) == 1
    backup_file = backups[0]
    assert backup_file.name.startswith("pre-migrate-0001_sqlite_baseline-to-head-")

    with closing(sqlite3.connect(str(backup_file))) as bconn:
        assert bconn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert bconn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0001_sqlite_baseline",)
        ]
        names = bconn.execute("SELECT name FROM engagements WHERE id='eng-legacy-1'").fetchall()
        assert names == [("Legacy assessment",)]
        # Backup has pre-0002 schema.
        assert "objective" not in {r[1] for r in bconn.execute("PRAGMA table_info(engagements)")}

    with closing(sqlite3.connect(str(db_file))) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0010_execution_readiness",)
        ]

    # Already at head: a second call performs no backup.
    upgrade_database(url)
    assert sorted(backup_dir.glob("pre-migrate-*.db")) == backups
    command.check(alembic_config(url))


def test_upgrade_backup_disk_space_check_aborts_before_ddl(tmp_path, monkeypatch):
    db_file = tmp_path / "tightdisk.db"
    url = _url(db_file)
    command.upgrade(alembic_config(url), "0001_sqlite_baseline")

    import collections

    fake_usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(
        "mendicant.db.migrate.shutil.disk_usage",
        lambda _p: fake_usage(total=10_000_000, used=9_999_999, free=1),
    )
    with pytest.raises(RuntimeError, match="Insufficient free disk space"):
        upgrade_database(url)

    # Source DB stayed at 0001 with no DDL applied.
    with closing(sqlite3.connect(str(db_file))) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0001_sqlite_baseline",)
        ]
    assert not (tmp_path / "backups").exists() or not list(
        (tmp_path / "backups").glob("pre-migrate-*.db")
    )


def test_check_database_drift_detects_real_index_drift(tmp_path):
    from alembic.util.exc import AutogenerateDiffsDetected

    db_file = tmp_path / "drift.db"
    url = _url(db_file)
    upgrade_database(url)
    check_database_drift(url)

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute("DROP INDEX ix_intents_claim")
        conn.commit()
    with pytest.raises(AutogenerateDiffsDetected):
        check_database_drift(url)


def test_partial_unique_indexes_and_admin_check_enforced(tmp_path):
    db_file = tmp_path / "constraints.db"
    url = _url(db_file)
    upgrade_database(url)
    meta = Base.metadata

    def insert(conn, table_name, values):
        t = meta.tables[table_name]
        data = dict(values)
        for col in t.columns:
            if col.name in data or col.primary_key or col.nullable or col.server_default is not None:
                continue
            if isinstance(col.type, sa.JSON):
                data[col.name] = "{}"
            elif isinstance(col.type, (sa.Integer, sa.Float)):
                data[col.name] = 0
            else:
                data[col.name] = "x"
        cols = list(data)
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f'INSERT INTO "{table_name}" ({", ".join(cols)}) VALUES ({placeholders})',
            [data[c] for c in cols],
        )

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        # chat_runs active uniqueness
        conn.execute("INSERT INTO chat_sessions (id, kind) VALUES ('cs1', 'task'), ('cs2', 'task')")
        conn.execute("INSERT INTO chat_runs (id, session_id, status) VALUES ('r1', 'cs1', 'running')")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO chat_runs (id, session_id, status) VALUES ('r2', 'cs1', 'queued')")
        conn.rollback()
        # Completed + running on same session allowed; separate session running allowed.
        conn.execute("INSERT INTO chat_runs (id, session_id, status) VALUES ('r3', 'cs1', 'completed')")
        conn.execute("INSERT INTO chat_runs (id, session_id, status) VALUES ('r4', 'cs2', 'running')")
        conn.commit()

        # llm_profiles default flags partial unique constraints
        insert(conn, "llm_profiles", {"id": "lp1", "name": "p1", "is_default": 1})
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "llm_profiles", {"id": "lp2", "name": "p2", "is_default": 1})
        conn.rollback()
        # Planner and worker default flags also enforce single default.
        insert(conn, "llm_profiles", {"id": "lpp1", "name": "pp1", "is_planner_default": 1})
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "llm_profiles", {"id": "lpp2", "name": "pp2", "is_planner_default": 1})
        conn.rollback()
        insert(conn, "llm_profiles", {"id": "lpw1", "name": "pw1", "is_worker_default": 1})
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "llm_profiles", {"id": "lpw2", "name": "pw2", "is_worker_default": 1})
        conn.rollback()

        # finding_retests running uniqueness and client_request_id idempotency
        insert(conn, "findings", {"id": "f1", "title": "Finding one"})
        insert(conn, "findings", {"id": "f2", "title": "Finding two"})
        conn.commit()
        conn.execute(
            "INSERT INTO finding_retests (id, finding_id, status) VALUES ('rt1', 'f1', 'running')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO finding_retests (id, finding_id, status) VALUES ('rt2', 'f1', 'running')"
            )
        conn.rollback()
        conn.execute(
            "INSERT INTO finding_retests (id, finding_id, status) VALUES "
            "('rt3', 'f1', 'completed'), ('rt4', 'f1', 'completed'), ('rt5', 'f2', 'running')"
        )
        conn.commit()
        conn.execute(
            "INSERT INTO finding_retests (id, finding_id, status, client_request_id) "
            "VALUES ('rtc1', 'f2', 'completed', 'req-dup')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO finding_retests (id, finding_id, status, client_request_id) "
                "VALUES ('rtc2', 'f1', 'completed', 'req-dup')"
            )
        conn.rollback()

        # admin_users single-row CHECK (id = 1)
        conn.execute("INSERT INTO admin_users (id, username, password_hash) VALUES (1, 'admin', 'h')")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO admin_users (id, username, password_hash) VALUES (2, 'other', 'h')")
        conn.rollback()


def test_downgrade_one_revision_and_reupgrade(tmp_path):
    db_file = tmp_path / "roundtrip.db"
    url = _url(db_file)
    cfg = alembic_config(url)
    upgrade_database(url)

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute(
            "INSERT INTO engagements (id, name, status, retention_policy, objective) "
            "VALUES ('e-rt', 'Roundtrip', 'draft', '{}', 'obj')"
        )
        conn.execute(
            "INSERT INTO facts (id, engagement_id, statement, metadata) "
            "VALUES ('fact-rt', 'e-rt', 'Roundtrip fact survives', '{}')"
        )
        conn.commit()

    command.downgrade(cfg, "0001_sqlite_baseline")
    with closing(sqlite3.connect(str(db_file))) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in _ALL_FTS_TABLES and r[0] != "alembic_version"
        }
        assert tables == set(build_baseline_metadata().tables)
        assert "objective" not in {r[1] for r in conn.execute("PRAGMA table_info(engagements)")}
        assert "retracted_at" not in {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"facts_ai", "facts_ad", "facts_au"} <= triggers

    command.upgrade(cfg, "head")
    command.check(cfg)
    with closing(sqlite3.connect(str(db_file))) as conn:
        assert conn.execute("SELECT objective FROM engagements WHERE id='e-rt'").fetchone()[0] is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # FTS trigger restored and index rebuilt from existing facts.
        hits = conn.execute(
            "SELECT fact_id FROM facts_fts WHERE facts_fts MATCH 'Roundtrip'"
        ).fetchall()
        assert ("fact-rt",) in hits


def test_0008_clears_only_draft_start_timestamps_and_preserves_execution_history(tmp_path):
    db_file = tmp_path / "draft-start-boundary.db"
    url = _url(db_file)
    cfg = alembic_config(url)
    command.upgrade(cfg, "0007_oversight_workspace")

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute(
            "INSERT INTO engagements (id, name, status, retention_policy) VALUES "
            "('draft-row', 'Unstarted draft', 'draft', '{}'), "
            "('running-row', 'Executed assessment', 'running', '{}')"
        )
        conn.commit()
        assert conn.execute("SELECT started_at IS NOT NULL FROM engagements").fetchall() == [(1,), (1,)]

    command.upgrade(cfg, "head")

    with closing(sqlite3.connect(str(db_file))) as conn:
        timestamps = dict(conn.execute("SELECT id, started_at FROM engagements"))
        assert timestamps["draft-row"] is None
        assert timestamps["running-row"] is not None
        started_col = next(
            row for row in conn.execute("PRAGMA table_info(engagements)") if row[1] == "started_at"
        )
        assert started_col[3] == 0
        assert started_col[4] is None

    command.check(cfg)


def test_0007_to_head_compatibility_backfills_and_roundtrip_preserves_data(tmp_path):
    db_file = tmp_path / "participant-routing-upgrade.db"
    url = _url(db_file)
    cfg = alembic_config(url)
    command.upgrade(cfg, "0007_oversight_workspace")

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO engagements (id, name, status, retention_policy) VALUES "
            "('draft-eng', 'Legacy draft', 'draft', '{}'), "
            "('running-eng', 'Legacy running', 'running', '{}')"
        )
        conn.execute(
            "INSERT INTO workers_runtime (engagement_id, worker_id, status) VALUES "
            "('running-eng', 'w-1', 'idle'), ('running-eng', 'w-2', 'running'), "
            "('draft-eng', 'w-3', 'paused')"
        )
        conn.execute(
            "INSERT INTO oversight_conversations (id, engagement_id, role, subject_id) "
            "VALUES ('conv-worker', 'running-eng', 'worker', 'w-1')"
        )
        conn.execute(
            "INSERT INTO oversight_messages "
            "(id, conversation_id, role, kind, content, delivery_status) VALUES "
            "(101, 'conv-worker', 'user', 'operator_message', 'preserve me', 'recorded')"
        )
        conn.execute(
            "INSERT INTO chat_sessions (id, engagement_id, kind, title) VALUES "
            "('legacy-task-chat', 'running-eng', 'task', 'Legacy main agent'), "
            "('legacy-retest-chat', 'running-eng', 'retest', 'Legacy retest'), "
            "('orphan-retest-chat', 'running-eng', 'retest', 'Orphan retest')"
        )
        conn.execute(
            "INSERT INTO findings (id, engagement_id, title, severity, status, metadata) VALUES "
            "('finding-legacy', 'running-eng', 'Legacy finding', 'medium', 'confirmed', '{}')"
        )
        conn.execute(
            "INSERT INTO finding_retests (id, finding_id, status, session_id) VALUES "
            "('retest-legacy', 'finding-legacy', 'completed', 'legacy-retest-chat')"
        )
        conn.execute(
            "INSERT INTO tool_executions "
            "(id, engagement_id, tool_name, args, duration_ms, exit_status, blocked_by_scope) "
            "VALUES ('legacy-timeout', 'running-eng', 'bash', '{}', 12, 'timeout', 0), "
            "('legacy-error', 'running-eng', 'bash', '{}', 5, 'error', 0)"
        )
        conn.commit()

    upgrade_database(url)

    with closing(sqlite3.connect(str(db_file))) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0010_execution_readiness",
        )
        incarnations = dict(conn.execute("SELECT worker_id, incarnation_id FROM workers_runtime"))
        assert set(incarnations) == {"w-1", "w-2", "w-3"}
        for value in incarnations.values():
            assert str(uuid.UUID(value)) == value
        assert len(set(incarnations.values())) == 3
        assert dict(conn.execute("SELECT worker_id, status FROM workers_runtime")) == {
            "w-1": "idle",
            "w-2": "running",
            "w-3": "paused",
        }
        incarnation_col = next(
            row for row in conn.execute("PRAGMA table_info(workers_runtime)") if row[1] == "incarnation_id"
        )
        assert incarnation_col[3] == 1

        assert conn.execute(
            "SELECT participant_role, participant_subject_id, participant_incarnation_id "
            "FROM chat_sessions WHERE id='legacy-retest-chat'"
        ).fetchone() == ("retester", "retest-legacy", "retest-legacy")
        assert conn.execute(
            "SELECT participant_role, participant_subject_id, participant_incarnation_id "
            "FROM chat_sessions WHERE id='legacy-task-chat'"
        ).fetchone() == (None, None, None)
        assert conn.execute(
            "SELECT participant_role, participant_subject_id, participant_incarnation_id "
            "FROM chat_sessions WHERE id='orphan-retest-chat'"
        ).fetchone() == (None, None, None)

        assert conn.execute(
            "SELECT started_at IS NULL FROM engagements WHERE id='draft-eng'"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT started_at IS NOT NULL FROM engagements WHERE id='running-eng'"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT content FROM oversight_messages WHERE id=101"
        ).fetchone() == ("preserve me",)
        assert conn.execute(
            "SELECT timed_out, exit_code, retrieval_status, source_tool_execution_id, "
            "diagnostics_json FROM tool_executions WHERE id='legacy-timeout'"
        ).fetchone() == (1, None, None, None, '{}')
        assert conn.execute(
            "SELECT timed_out, exit_code FROM tool_executions WHERE id='legacy-error'"
        ).fetchone() == (0, None)

        indexes = {
            row[1]
            for row in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type='index' "
                "AND tbl_name IN ('worker_directives', 'chat_sessions')"
            )
        }
        assert {
            "ix_worker_directives_worker_state",
            "ix_worker_directives_target_state",
            "ix_worker_directives_conversation",
            "ix_chat_sessions_participant",
        } <= indexes

        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO oversight_messages "
            "(id, conversation_id, role, kind, content, delivery_status) VALUES "
            "(102, 'conv-worker', 'user', 'operator_message', 'directive cascade', 'recorded')"
        )
        conn.execute(
            "INSERT INTO worker_directives "
            "(id, engagement_id, worker_id, conversation_id, operator_message_id, content) "
            "VALUES ('directive-1', 'running-eng', 'w-1', 'conv-worker', 102, 'cascade check')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO worker_directives "
                "(id, engagement_id, worker_id, conversation_id, operator_message_id, content) "
                "VALUES ('directive-dup', 'running-eng', 'w-1', 'conv-worker', 102, 'duplicate')"
            )
        conn.rollback()
        assert conn.execute(
            "SELECT COUNT(*) FROM worker_directives WHERE operator_message_id=102"
        ).fetchone() == (1,)
        conn.execute("DELETE FROM oversight_messages WHERE id=102")
        assert conn.execute(
            "SELECT COUNT(*) FROM worker_directives WHERE operator_message_id=102"
        ).fetchone() == (0,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.commit()

    backups = list((tmp_path / "backups").glob("pre-migrate-0007_oversight_workspace-to-head-*.db"))
    assert len(backups) == 1
    with closing(sqlite3.connect(str(backups[0]))) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert backup.execute("SELECT content FROM oversight_messages WHERE id=101").fetchone() == (
            "preserve me",
        )
        assert "incarnation_id" not in {
            row[1] for row in backup.execute("PRAGMA table_info(workers_runtime)")
        }

    check_database_drift(url)
    command.downgrade(cfg, "0007_oversight_workspace")
    with closing(sqlite3.connect(str(db_file))) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "worker_directives" not in tables
        assert conn.execute(
            "SELECT content FROM oversight_messages WHERE id=101"
        ).fetchone() == ("preserve me",)
        assert conn.execute(
            "SELECT started_at IS NOT NULL FROM engagements WHERE id='draft-eng'"
        ).fetchone() == (1,)
        started_col = next(
            row for row in conn.execute("PRAGMA table_info(engagements)") if row[1] == "started_at"
        )
        assert started_col[3] == 1
        assert started_col[4] is not None and "CURRENT_TIMESTAMP" in started_col[4].upper()
        chat_columns = {row[1] for row in conn.execute("PRAGMA table_info(chat_sessions)")}
        assert not {
            "participant_role",
            "participant_subject_id",
            "participant_incarnation_id",
        } & chat_columns
        runtime_columns = {row[1] for row in conn.execute("PRAGMA table_info(workers_runtime)")}
        assert "incarnation_id" not in runtime_columns
        execution_columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_executions)")}
        assert not {
            "exit_code",
            "timed_out",
            "diagnostics_json",
            "retrieval_status",
            "source_tool_execution_id",
        } & execution_columns
        assert "ix_chat_sessions_participant" not in {
            row[1] for row in conn.execute("PRAGMA index_list(chat_sessions)")
        }
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    command.upgrade(cfg, "head")
    command.check(cfg)
    with closing(sqlite3.connect(str(db_file))) as conn:
        assert conn.execute(
            "SELECT participant_role FROM chat_sessions WHERE id='legacy-retest-chat'"
        ).fetchone() == ("retester",)
        assert conn.execute(
            "SELECT started_at IS NULL FROM engagements WHERE id='draft-eng'"
        ).fetchone() == (1,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
