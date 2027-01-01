"""Data backfill, asset dedupe, and FTS sync tests for 0002_platform_core."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from mendicant.alembic.baseline_0001 import build_baseline_metadata
from mendicant.db.migrate import alembic_config, upgrade_database

BASELINE_META = build_baseline_metadata()


def _url(db_file: Path) -> str:
    return f"sqlite+aiosqlite:///{db_file.as_posix()}"


def _insert_baseline(conn: sqlite3.Connection, table_name: str, values: dict) -> None:
    t = BASELINE_META.tables[table_name]
    data = dict(values)
    for col in t.columns:
        if col.name in data or col.primary_key or col.nullable or col.server_default is not None:
            continue
        if isinstance(col.type, sa.JSON):
            data[col.name] = "[]" if col.name in ("skill_tags", "allowed_mcp_categories", "evidence_ids") else "{}"
        elif isinstance(col.type, sa.Boolean):
            data[col.name] = 0
        elif isinstance(col.type, (sa.Integer, sa.Float)):
            data[col.name] = 0
        else:
            data[col.name] = "legacy"
    cols = list(data)
    placeholders = ", ".join("?" for _ in cols)
    conn.execute(
        f'INSERT INTO "{table_name}" ({", ".join(cols)}) VALUES ({placeholders})',
        [data[c] for c in cols],
    )


def _build_0001_db(db_file: Path) -> None:
    command.upgrade(alembic_config(_url(db_file)), "0001_sqlite_baseline")


def test_0001_to_0002_backfills_and_fts_sync(tmp_path):
    db_file = tmp_path / "backfill.db"
    _build_0001_db(db_file)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old_created = (now - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S.%f")
    recent_created = now.strftime("%Y-%m-%d %H:%M:%S.%f")

    with closing(sqlite3.connect(str(db_file))) as conn:
        _insert_baseline(conn, "engagements", {"id": "e-paused", "name": "Has open", "status": "active"})
        _insert_baseline(conn, "engagements", {"id": "e-draft", "name": "No open", "status": "active"})
        _insert_baseline(conn, "engagements", {"id": "e-arch", "name": "Archived", "status": "archived"})
        _insert_baseline(conn, "engagements", {"id": "e-weird", "name": "Unknown", "status": "custom_old"})

        _insert_baseline(conn, "goals", {"id": "g-orphan", "title": "Orphan goal", "status": "active"})
        _insert_baseline(conn, "goals", {"id": "g-linked", "title": "Linked goal", "status": "active"})

        _insert_baseline(
            conn,
            "intents",
            {
                "id": "i-open",
                "engagement_id": "e-paused",
                "goal_id": None,
                "instruction": "Open recon",
                "status": "running",
            },
        )

        _insert_baseline(
            conn,
            "intents",
            {
                "id": "i-early",
                "engagement_id": "e-draft",
                "goal_id": "g-linked",
                "instruction": "Earlier linked",
                "status": "completed",
                "created_at": "2026-01-01 00:00:00.000000",
            },
        )
        _insert_baseline(
            conn,
            "intents",
            {
                "id": "i-late",
                "engagement_id": "e-paused",
                "goal_id": "g-linked",
                "instruction": "Later linked",
                "status": "completed",
                "created_at": "2026-06-01 00:00:00.000000",
            },
        )

        _insert_baseline(
            conn,
            "tool_executions",
            {"id": "te-linked", "intent_id": "i-early", "tool_name": "curl", "args": "{}"},
        )
        _insert_baseline(
            conn,
            "tool_executions",
            {"id": "te-standalone", "intent_id": None, "tool_name": "whoami", "args": "{}"},
        )

        _insert_baseline(
            conn,
            "tool_approvals",
            {
                "id": "ta-old",
                "tool_name": "nmap",
                "args": "{}",
                "status": "pending",
                "created_at": old_created,
            },
        )
        _insert_baseline(
            conn,
            "tool_approvals",
            {
                "id": "ta-new",
                "tool_name": "nmap",
                "args": "{}",
                "status": "pending",
                "created_at": recent_created,
            },
        )

        _insert_baseline(
            conn,
            "facts",
            {
                "id": "fact-legacy-1",
                "engagement_id": "e-draft",
                "statement": "Legacy ZebraOmegaToken observation on host",
                "summary": "ZebraOmegaToken summary",
            },
        )
        conn.commit()

    upgrade_database(_url(db_file))
    command.check(alembic_config(_url(db_file)))

    with closing(sqlite3.connect(str(db_file))) as conn:
        statuses = dict(conn.execute("SELECT id, status FROM engagements").fetchall())
        assert statuses["e-paused"] == "paused"
        assert statuses["e-draft"] == "draft"
        assert statuses["e-arch"] == "archived"
        assert statuses["e-weird"] == "draft"

        orphan_eng = conn.execute(
            "SELECT engagement_id FROM goals WHERE id = 'g-orphan'"
        ).fetchone()[0]
        assert orphan_eng is not None
        assert orphan_eng != "e-draft"
        imported = conn.execute(
            "SELECT name, status FROM engagements WHERE id = ?", (orphan_eng,)
        ).fetchone()
        assert imported == ("Imported legacy goals", "draft")
        # Goal with linked intents got earliest intent's engagement.
        assert conn.execute(
            "SELECT engagement_id FROM goals WHERE id = 'g-linked'"
        ).fetchone()[0] == "e-draft"
        assert conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 2

        assert conn.execute(
            "SELECT engagement_id FROM tool_executions WHERE id = 'te-linked'"
        ).fetchone()[0] == "e-draft"
        assert conn.execute(
            "SELECT engagement_id FROM tool_executions WHERE id = 'te-standalone'"
        ).fetchone()[0] is None

        assert dict(conn.execute("SELECT id, status FROM tool_approvals").fetchall()) == {
            "ta-old": "expired",
            "ta-new": "pending",
        }
        prov, importance = conn.execute(
            "SELECT provenance, importance FROM facts WHERE id = 'fact-legacy-1'"
        ).fetchone()
        assert prov == "agent_reported"
        assert importance == 5

        # facts_fts rebuilt and queryable.
        assert conn.execute(
            "SELECT fact_id FROM facts_fts WHERE facts_fts MATCH 'ZebraOmegaToken'"
        ).fetchall() == [("fact-legacy-1",)]

        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # worker_steps_fts insert/update/delete trigger sync.
        cur = conn.execute(
            "INSERT INTO worker_steps (engagement_id, intent_id, step_index, kind, summary) "
            "VALUES ('e-draft', 'i-early', 1, 'tool_call', 'Initial kerberoast hunt')"
        )
        step_id = cur.lastrowid
        conn.commit()
        assert conn.execute(
            "SELECT rowid FROM worker_steps_fts WHERE worker_steps_fts MATCH 'kerberoast'"
        ).fetchall() == [(step_id,)]

        conn.execute(
            "UPDATE worker_steps SET summary = 'Second vendetta token' WHERE id = ?", (step_id,)
        )
        conn.commit()
        assert conn.execute(
            "SELECT rowid FROM worker_steps_fts WHERE worker_steps_fts MATCH 'kerberoast'"
        ).fetchall() == []
        assert conn.execute(
            "SELECT rowid FROM worker_steps_fts WHERE worker_steps_fts MATCH 'vendetta'"
        ).fetchall() == [(step_id,)]

        # Cross-engagement filter pattern on joined search.
        conn.execute(
            "INSERT INTO worker_steps (engagement_id, intent_id, step_index, kind, summary) "
            "VALUES ('e-paused', NULL, 1, 'assistant_note', 'Foreign vendetta leak token')"
        )
        conn.commit()
        rows = conn.execute(
            "SELECT w.id FROM worker_steps_fts "
            "JOIN worker_steps w ON w.rowid = worker_steps_fts.rowid "
            "WHERE worker_steps_fts MATCH 'vendetta' AND w.engagement_id = ?",
            ("e-draft",),
        ).fetchall()
        assert rows == [(step_id,)]

        conn.execute("DELETE FROM worker_steps WHERE id = ?", (step_id,))
        conn.commit()
        remaining = conn.execute(
            "SELECT rowid FROM worker_steps_fts WHERE worker_steps_fts MATCH 'vendetta'"
        ).fetchall()
        assert (step_id,) not in remaining
        assert conn.execute(
            "SELECT rowid FROM worker_steps_fts WHERE rowid = ?", (step_id,)
        ).fetchall() == []


def test_asset_node_dedupe_before_unique_index(tmp_path):
    db_file = tmp_path / "dedupe.db"
    _build_0001_db(db_file)

    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute("DROP INDEX uq_asset_nodes_type_value")
        _insert_baseline(conn, "engagements", {"id": "e1", "name": "Dedupe", "status": "active"})
        _insert_baseline(conn, "asset_nodes", {"id": "node-survivor", "node_type": "host", "value": "10.0.0.7"})
        _insert_baseline(conn, "asset_nodes", {"id": "node-loser", "node_type": "host", "value": "10.0.0.7"})
        _insert_baseline(conn, "asset_nodes", {"id": "node-peer", "node_type": "service", "value": "https://10.0.0.7"})

        for eid, src, dst, etype in (
            ("edge-a", "node-survivor", "node-peer", "exposes"),
            ("edge-b", "node-loser", "node-peer", "exposes"),  # merges into edge-a
            ("edge-c", "node-peer", "node-loser", "references"),  # remaps to survivor
        ):
            _insert_baseline(
                conn,
                "asset_edges",
                {"id": eid, "src_id": src, "dst_id": dst, "edge_type": etype},
            )

        _insert_baseline(
            conn, "intents", {"id": "int-a", "instruction": "a", "status": "completed"}
        )
        _insert_baseline(
            conn, "intents", {"id": "int-b", "instruction": "b", "status": "completed"}
        )
        _insert_baseline(conn, "intent_assets", {"intent_id": "int-a", "asset_node_id": "node-survivor"})
        _insert_baseline(conn, "intent_assets", {"intent_id": "int-a", "asset_node_id": "node-loser"})
        _insert_baseline(conn, "intent_assets", {"intent_id": "int-b", "asset_node_id": "node-loser"})

        _insert_baseline(
            conn, "facts", {"id": "f-1", "engagement_id": "e1", "statement": "fact one"}
        )
        _insert_baseline(conn, "fact_assets", {"fact_id": "f-1", "asset_node_id": "node-loser"})
        _insert_baseline(
            conn,
            "findings",
            {"id": "find-1", "title": "Finding", "node_id": "node-loser"},
        )
        _insert_baseline(
            conn, "finding_assets", {"finding_id": "find-1", "asset_node_id": "node-loser"}
        )
        conn.commit()

    upgrade_database(_url(db_file))

    with closing(sqlite3.connect(str(db_file))) as conn:
        nodes = conn.execute(
            "SELECT id, node_type, value FROM asset_nodes WHERE value = '10.0.0.7' AND node_type = 'host'"
        ).fetchall()
        assert nodes == [("node-survivor", "host", "10.0.0.7")]

        edges = set(
            conn.execute("SELECT src_id, dst_id, edge_type FROM asset_edges").fetchall()
        )
        assert edges == {
            ("node-survivor", "node-peer", "exposes"),
            ("node-peer", "node-survivor", "references"),
        }

        assert sorted(
            conn.execute("SELECT intent_id, asset_node_id FROM intent_assets").fetchall()
        ) == [("int-a", "node-survivor"), ("int-b", "node-survivor")]
        assert conn.execute("SELECT asset_node_id FROM fact_assets").fetchall() == [
            ("node-survivor",)
        ]
        assert conn.execute("SELECT asset_node_id FROM finding_assets").fetchall() == [
            ("node-survivor",)
        ]
        assert conn.execute(
            "SELECT node_id FROM findings WHERE id = 'find-1'"
        ).fetchone()[0] == "node-survivor"

        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list(asset_nodes)")}
        assert indexes.get("uq_asset_nodes_company_type_value") == 1
        idx_cols = [
            r[2] for r in conn.execute("PRAGMA index_info(uq_asset_nodes_company_type_value)")
        ]
        assert idx_cols == ["company", "node_type", "value"]

        # Unique constraint on (company, node_type, value) is live now.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO asset_nodes (id, company, node_type, value, metadata, in_scope) "
                "VALUES ('dup-new', '', 'host', '10.0.0.7', '{}', 1)"
            )
        conn.rollback()

    command.check(alembic_config(_url(db_file)))
