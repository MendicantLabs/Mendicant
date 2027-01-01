"""Platform core schema for Mendicant M0.

Revision ID: 0002_platform_core
Revises: 0001_sqlite_baseline
Create Date: 2026-12-28

Includes PRD 7.2 table alterations, PRD 7.3 new tables, and PRD 7.9 supporting
tables in ONE linear migration (reconciling the PRD 14.1 mention of a separate
0003 migration).

Legacy data mapping decisions:
- engagements.status: 'archived' stays 'archived'. 'active' becomes 'paused'
  when the engagement has intents in ('queued', 'running'), otherwise 'draft'.
  Lifecycle statuses ('draft', 'queued', 'starting', 'running', 'pausing',
  'paused', 'stopping', 'completed', 'stopped', 'failed', 'interrupted') are
  preserved; any other legacy status maps to 'draft'. Python-side default on
  Engagement.status for new ORM rows is 'draft' (existing column and its lack
  of a DB-level server default are retained for compatibility).
- intents.status values are left unchanged (TaskEngine only dispatches
  'running' tasks; legacy queued rows never auto-start workers).
- tool_approvals pending rows older than 24 hours become 'expired'.
- goals.engagement_id comes from the earliest linked intent with non-null
  engagement_id; orphan goals attach to a synthetic engagement named
  'Imported legacy goals' and are never dropped.
- tool_executions.engagement_id backfills from intents.engagement_id via
  intent_id. It stays NULL when intent_id is NULL (standalone chat tool runs,
  PRD 4.1), deliberately overriding PRD 14.1's NOT NULL suggestion.
- asset_nodes deduplicates on (company, node_type, value) into the first-seen
  (lowest rowid) survivor before creating uq_asset_nodes_company_type_value.
  ASSET_NODE_TYPES excludes legacy 'credential' for new inserts while existing
  'credential' rows remain readable.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from alembic import context, op

from mendicant.alembic.fts import (
    create_facts_fts,
    create_worker_steps_fts,
    drop_facts_fts,
    drop_worker_steps_fts,
    has_fts5,
    rebuild_facts_fts,
)

logger = logging.getLogger("alembic.mendicant.0002")

revision = "0002_platform_core"
down_revision = "0001_sqlite_baseline"
branch_labels = None
depends_on = None

IMPORTED_GOALS_ENGAGEMENT_ID = "00000000-0000-4000-8000-000000000001"
ENGAGEMENT_LIFECYCLE_STATUSES = (
    "draft",
    "queued",
    "starting",
    "running",
    "pausing",
    "paused",
    "stopping",
    "completed",
    "stopped",
    "failed",
    "interrupted",
)


def _has_fts5(bind) -> bool:
    return has_fts5(bind)


def _map_engagement_status(bind) -> None:
    lifecycle_sql = ", ".join(f"'{s}'" for s in ENGAGEMENT_LIFECYCLE_STATUSES)
    bind.exec_driver_sql(
        "UPDATE engagements SET status = CASE "
        "WHEN status = 'archived' THEN 'archived' "
        "WHEN status = 'active' THEN (CASE WHEN EXISTS ("
        "SELECT 1 FROM intents i WHERE i.engagement_id = engagements.id "
        "AND i.status IN ('queued', 'running')) THEN 'paused' ELSE 'draft' END) "
        f"WHEN status IN ({lifecycle_sql}) THEN status "
        "ELSE 'draft' END"
    )


def _dedupe_asset_nodes(bind) -> int:
    rows = bind.exec_driver_sql(
        "SELECT id, company, node_type, value FROM asset_nodes ORDER BY rowid ASC"
    ).all()
    survivors: dict[tuple[str, str, str], str] = {}
    merges: list[tuple[str, str]] = []
    for node_id, company, node_type, value in rows:
        key = (company, node_type, value)
        if key not in survivors:
            survivors[key] = node_id
        else:
            merges.append((node_id, survivors[key]))

    for loser_id, survivor_id in merges:
        edge_rows = bind.execute(sa.text(
                "SELECT src_id, dst_id, edge_type, metadata, created_at, updated_at "
                "FROM asset_edges WHERE src_id = :loser OR dst_id = :loser"
            ).bindparams(loser=loser_id)
        ).all()
        for src_id, dst_id, edge_type, metadata, created_at, updated_at in edge_rows:
            new_src = survivor_id if src_id == loser_id else src_id
            new_dst = survivor_id if dst_id == loser_id else dst_id
            bind.execute(sa.text(
                    "INSERT OR IGNORE INTO asset_edges "
                    "(id, src_id, dst_id, edge_type, metadata, created_at, updated_at) "
                    "VALUES (:id, :src, :dst, :etype, :meta, :created, :updated)"
                ).bindparams(
                    id=str(uuid.uuid4()),
                    src=new_src,
                    dst=new_dst,
                    etype=edge_type,
                    meta=metadata,
                    created=created_at,
                    updated=updated_at,
                )
            )
        bind.execute(sa.text("DELETE FROM asset_edges WHERE src_id = :loser OR dst_id = :loser").bindparams(
                loser=loser_id
            )
        )
        for table_name, fk_col in (
            ("intent_assets", "intent_id"),
            ("fact_assets", "fact_id"),
            ("finding_assets", "finding_id"),
        ):
            bind.execute(sa.text(
                    f"INSERT OR IGNORE INTO {table_name} ({fk_col}, asset_node_id, created_at) "
                    f"SELECT {fk_col}, :survivor, created_at FROM {table_name} "
                    "WHERE asset_node_id = :loser"
                ).bindparams(survivor=survivor_id, loser=loser_id)
            )
            bind.execute(sa.text(
                    f"DELETE FROM {table_name} WHERE asset_node_id = :loser"
                ).bindparams(loser=loser_id)
            )
        bind.execute(sa.text("UPDATE findings SET node_id = :survivor WHERE node_id = :loser").bindparams(
                survivor=survivor_id, loser=loser_id
            )
        )
        bind.execute(sa.text("DELETE FROM asset_nodes WHERE id = :loser").bindparams(loser=loser_id)
        )

    msg = f"0002_platform_core deduplicated {len(merges)} legacy asset node(s)"
    logger.info(msg)
    return len(merges)


def _backfill_goals(bind) -> None:
    bind.exec_driver_sql(
        "UPDATE goals SET engagement_id = ("
        "SELECT i.engagement_id FROM intents i "
        "WHERE i.goal_id = goals.id AND i.engagement_id IS NOT NULL "
        "ORDER BY i.created_at ASC LIMIT 1) "
        "WHERE engagement_id IS NULL"
    )
    orphan_count = bind.exec_driver_sql(
        "SELECT COUNT(*) FROM goals WHERE engagement_id IS NULL"
    ).scalar_one()
    if orphan_count:
        bind.execute(sa.text(
                "INSERT OR IGNORE INTO engagements "
                "(id, name, status, retention_policy, company, scope_json, config_json) "
                "VALUES (:eid, 'Imported legacy goals', 'draft', '{}', '', '{}', '{}')"
            ).bindparams(eid=IMPORTED_GOALS_ENGAGEMENT_ID)
        )
        bind.execute(sa.text("UPDATE goals SET engagement_id = :eid WHERE engagement_id IS NULL").bindparams(
                eid=IMPORTED_GOALS_ENGAGEMENT_ID
            )
        )


def _backfill_tool_executions(bind) -> None:
    bind.exec_driver_sql(
        "UPDATE tool_executions SET engagement_id = ("
        "SELECT i.engagement_id FROM intents i WHERE i.id = tool_executions.intent_id"
        ") WHERE intent_id IS NOT NULL AND engagement_id IS NULL"
    )


def _expire_stale_approvals(bind) -> None:
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=24)
    bind.execute(
        sa.text(
            "UPDATE tool_approvals SET status = 'expired' "
            "WHERE status = 'pending' AND created_at < :cutoff"
        ).bindparams(cutoff=cutoff)
    )


def _reindex_facts_fts(bind) -> None:
    rebuild_facts_fts(bind)
    # Freshly created FTS5 tables have empty content; populate from base facts.
    bind.exec_driver_sql(
        "INSERT INTO facts_fts(rowid, fact_id, engagement_id, statement, summary) "
        "SELECT f.rowid, f.id, f.engagement_id, f.statement, COALESCE(f.summary, '') "
        "FROM facts f WHERE f.rowid NOT IN (SELECT rowid FROM facts_fts)"
    )


def _create_all_new_tables() -> None:
    op.create_table(
        'artifacts',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('filename', sa.String(512), nullable=True),
        sa.Column('mime_type', sa.String(128), nullable=False, server_default=sa.text("'application/octet-stream'")),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('compressed_size', sa.Integer(), nullable=True),
        sa.Column('encoding', sa.String(16), nullable=False, server_default=sa.text("'identity'")),
        sa.Column('storage', sa.String(16), nullable=False),
        sa.Column('storage_uri', sa.Text(), nullable=True),
        sa.Column('contains_sensitive', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('redacted', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('retention_class', sa.String(16), nullable=False, server_default=sa.text("'standard'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_artifacts_engagement_created', 'artifacts', ['engagement_id', 'created_at'])
    op.create_index('ix_artifacts_sha256', 'artifacts', ['sha256'])

    op.create_table(
        'artifact_blobs',
        sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
    )

    op.create_table(
        'chat_sessions',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('title', sa.String(256), nullable=False, server_default=sa.text("'New chat'")),
        sa.Column('mode', sa.String(16), nullable=False, server_default=sa.text("'guided'")),
        sa.Column('llm_profile_id', sa.String(64), sa.ForeignKey('llm_profiles.id', ondelete='SET NULL'), nullable=True),
        sa.Column('sandbox_id', sa.String(128), nullable=True),
        sa.Column('archived', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_chat_sessions_archived_updated', 'chat_sessions', ['archived', 'updated_at'])
    op.create_index('ix_chat_sessions_engagement_updated', 'chat_sessions', ['engagement_id', 'updated_at'])

    op.create_table(
        'traffic_interactions',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('tool_execution_id', sa.String(36), sa.ForeignKey('tool_executions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('proxy_task_tag', sa.String(64), nullable=True),
        sa.Column('method', sa.String(16), nullable=False),
        sa.Column('scheme', sa.String(8), nullable=False),
        sa.Column('host', sa.String(255), nullable=False),
        sa.Column('port', sa.Integer(), nullable=False),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('status_code', sa.Integer(), nullable=True),
        sa.Column('req_headers', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('res_headers', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('req_body_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('res_body_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('req_truncated', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('res_truncated', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('duration_ms', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_traffic_engagement_id', 'traffic_interactions', ['engagement_id', 'id'])
    op.create_index('ix_traffic_host_id', 'traffic_interactions', ['host', 'id'])
    op.create_index('ix_traffic_status_code', 'traffic_interactions', ['status_code'])
    op.create_index('ix_traffic_tool_execution_id', 'traffic_interactions', ['tool_execution_id'])

    op.create_table(
        'worker_steps',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='CASCADE'), nullable=True),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=True),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('step_index', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('tool_name', sa.String(128), nullable=True),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('args_digest', sa.String(64), nullable=True),
        sa.Column('duration_ms', sa.Float(), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_worker_steps_engagement_id', 'worker_steps', ['engagement_id', 'id'])
    op.create_index('ix_worker_steps_session_id', 'worker_steps', ['session_id', 'id'])
    op.create_index('uq_worker_steps_intent_step', 'worker_steps', ['intent_id', 'step_index'], unique=True, sqlite_where=sa.text('intent_id IS NOT NULL'))

    op.create_table(
        'task_plans',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('step_key', sa.String(64), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(300), nullable=False),
        sa.Column('status', sa.String(24), nullable=False, server_default=sa.text("'pending'")),
        sa.Column('depends_on_keys', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('completed_fact_ids', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('engagement_id', 'step_key', name='uq_task_plans_engagement_step'),
    )
    op.create_index('ix_task_plans_engagement_position', 'task_plans', ['engagement_id', 'position'])

    op.create_table(
        'chat_messages',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('role', sa.String(16), nullable=False),
        sa.Column('content', sa.Text(), nullable=True),
        sa.Column('payload', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_chat_messages_session_id', 'chat_messages', ['session_id', 'id'])

    op.create_table(
        'chat_runs',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('prompt_message_id', sa.Integer(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('uq_one_active_run_per_session', 'chat_runs', ['session_id'], unique=True, sqlite_where=sa.text("status IN ('queued', 'running')"))

    op.create_table(
        'finding_evidence',
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('evidence_id', sa.String(36), sa.ForeignKey('evidence.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_finding_evidence_evidence', 'finding_evidence', ['evidence_id'])

    op.create_table(
        'activity_events',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('session_id', sa.String(36), nullable=True),
        sa.Column('kind', sa.String(48), nullable=False),
        sa.Column('actor', sa.String(64), nullable=False, server_default=sa.text("'system'")),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('payload', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_activity_events_engagement_id', 'activity_events', ['engagement_id', 'id'])
    op.create_index('ix_activity_events_session_id', 'activity_events', ['session_id', 'id'])

    op.create_table(
        'audit_log',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('actor', sa.String(128), nullable=False),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('target_type', sa.String(64), nullable=True),
        sa.Column('target_id', sa.String(64), nullable=True),
        sa.Column('remote_ip', sa.String(64), nullable=True),
        sa.Column('diff_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_audit_log_action_created', 'audit_log', ['action', 'created_at'])
    op.create_index('ix_audit_log_created_at', 'audit_log', ['created_at'])

    op.create_table(
        'finding_retests',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('conclusion', sa.String(24), nullable=True),
        sa.Column('context_note', sa.Text(), nullable=True),
        sa.Column('constraints_text', sa.Text(), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('llm_profile_id', sa.String(64), nullable=True),
        sa.Column('evidence_ids', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('client_request_id', sa.String(64), nullable=True),
    )
    op.create_index('ix_finding_retests_finding_created', 'finding_retests', ['finding_id', 'created_at'])
    op.create_index('uq_finding_retests_client_request_id', 'finding_retests', ['client_request_id'], unique=True, sqlite_where=sa.text('client_request_id IS NOT NULL'))
    op.create_index('uq_finding_retests_running_finding', 'finding_retests', ['finding_id'], unique=True, sqlite_where=sa.text("status = 'running'"))

    op.create_table(
        'mcp_servers',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('transport', sa.String(16), nullable=False),
        sa.Column('command', sa.String(512), nullable=True),
        sa.Column('args', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('env_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('url', sa.String(1024), nullable=True),
        sa.Column('headers_ciphertext', sa.Text(), nullable=True),
        sa.Column('env_ciphertext', sa.Text(), nullable=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('task_scoped', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('trust', sa.String(24), nullable=False, server_default=sa.text("'unreviewed'")),
        sa.Column('last_status', sa.String(24), nullable=False, server_default=sa.text("'stopped'")),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('tools_cache', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('last_connected_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )

    op.create_table(
        'role_configs',
        sa.Column('role', sa.String(32), primary_key=True, nullable=False),
        sa.Column('system_prompt', sa.Text(), nullable=False),
        sa.Column('prompt_is_custom', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('llm_profile_id', sa.String(64), sa.ForeignKey('llm_profiles.id', ondelete='SET NULL'), nullable=True),
        sa.Column('max_steps', sa.Integer(), nullable=True),
        sa.Column('temperature', sa.Float(), nullable=True),
        sa.Column('extra', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        'custom_tools',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(64), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('category', sa.String(64), nullable=False, server_default=sa.text("'custom'")),
        sa.Column('executable', sa.String(255), nullable=False),
        sa.Column('argv_template', sa.JSON(), nullable=False),
        sa.Column('input_schema', sa.JSON(), nullable=False),
        sa.Column('timeout_s', sa.Float(), nullable=False, server_default=sa.text('120')),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )

    op.create_table(
        'admin_users',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('username', sa.String(64), nullable=False),
        sa.Column('password_hash', sa.Text(), nullable=False),
        sa.Column('token_version', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('username'),
        sa.CheckConstraint('id = 1', name='ck_admin_users_single_row'),
    )

    op.create_table(
        'auth_sessions',
        sa.Column('token_hash', sa.String(64), primary_key=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('admin_users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('csrf_secret', sa.String(64), nullable=False),
        sa.Column('token_version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('remote_ip', sa.String(64), nullable=True),
    )
    op.create_index('ix_auth_sessions_expires_at', 'auth_sessions', ['expires_at'])

    op.create_table(
        'app_settings',
        sa.Column('key', sa.String(64), primary_key=True, nullable=False),
        sa.Column('value_json', sa.JSON(), nullable=False),
        sa.Column('is_secret', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        'llm_call_records',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('session_id', sa.String(36), nullable=True),
        sa.Column('intent_id', sa.String(36), nullable=True),
        sa.Column('role', sa.String(32), nullable=False),
        sa.Column('llm_profile_id', sa.String(64), nullable=True),
        sa.Column('model', sa.String(256), nullable=False),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('request_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('response_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('tool_calls', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('latency_ms', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_llm_call_records_engagement_id', 'llm_call_records', ['engagement_id'])

    op.create_table(
        'steering_actions',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('status', sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column('action_json', sa.JSON(), nullable=False),
        sa.Column('result_summary', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_steering_actions_engagement_id', 'steering_actions', ['engagement_id'])
    op.create_index('ix_steering_actions_session_status', 'steering_actions', ['session_id', 'status'])

    op.create_table(
        'trusted_rules',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tool_name', sa.String(128), nullable=True),
        sa.Column('rule_type', sa.String(24), nullable=False),
        sa.Column('rule_value', sa.String(255), nullable=False),
        sa.Column('created_by', sa.String(64), nullable=False, server_default=sa.text("'operator'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_trusted_rules_engagement_id', 'trusted_rules', ['engagement_id'])
    op.create_index('uq_trusted_rules_scope_rule', 'trusted_rules', ['engagement_id', 'rule_type', 'rule_value'], unique=True)

    op.create_table(
        'engagement_assets',
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('asset_node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('in_scope', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_engagement_assets_asset_node_id', 'engagement_assets', ['asset_node_id'])

def upgrade() -> None:
    bind = op.get_bind()
    if context.is_offline_mode():
        raise RuntimeError("Use online Alembic upgrade for SQLite databases")

    # 1. Engagements: add columns, map legacy statuses.
    with op.batch_alter_table('engagements', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('company', sa.String(256), nullable=False, server_default=sa.text("''")))
        batch_op.add_column(sa.Column('objective', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('rules_of_engagement', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('mode', sa.String(16), nullable=False, server_default=sa.text("'guided'")))
        batch_op.add_column(sa.Column('concurrency', sa.Integer(), nullable=False, server_default=sa.text('3')))
        batch_op.add_column(sa.Column('network_mode', sa.String(24), nullable=False, server_default=sa.text("'bridge_egress'")))
        batch_op.add_column(sa.Column('sandbox_image', sa.String(128), nullable=True))
        batch_op.add_column(sa.Column('scope_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        batch_op.add_column(sa.Column('config_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        batch_op.add_column(sa.Column('status_reason', sa.String(128), nullable=True))
        batch_op.add_column(sa.Column('state_version', sa.Integer(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('lease_owner', sa.String(64), nullable=True))
        batch_op.add_column(sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('client_request_id', sa.String(64), nullable=True))
        batch_op.add_column(sa.Column('tokens_used', sa.Integer(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('cost_usd', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('token_budget', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('cost_budget_usd', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('time_budget_s', sa.Integer(), nullable=True))
    _map_engagement_status(bind)
    op.create_index('ix_engagements_status_archived', 'engagements', ['status', 'archived_at'])
    op.create_index('uq_engagements_client_request_id', 'engagements', ['client_request_id'], unique=True, sqlite_where=sa.text('client_request_id IS NOT NULL'))

    # 2. Asset nodes/edges: company-aware uniqueness and reverse lookup indexes.
    # DROP INDEX IF EXISTS supports legacy fixtures that dropped it already.
    bind.exec_driver_sql("DROP INDEX IF EXISTS uq_asset_nodes_type_value")
    with op.batch_alter_table('asset_nodes', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('company', sa.String(256), nullable=False, server_default=sa.text("''")))
        batch_op.add_column(sa.Column('in_scope', sa.Boolean(), nullable=False, server_default=sa.text('1')))
        batch_op.add_column(sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True))
    _dedupe_asset_nodes(bind)
    op.create_index(
        "uq_asset_nodes_company_type_value",
        "asset_nodes",
        ["company", "node_type", "value"],
        unique=True,
    )
    op.create_index('ix_asset_nodes_company_node_type', 'asset_nodes', ['company', 'node_type'])
    with op.batch_alter_table('asset_edges', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('company', sa.String(256), nullable=False, server_default=sa.text("''")))
    op.create_index('ix_asset_edges_dst_id', 'asset_edges', ['dst_id'])
    op.create_index('ix_asset_edges_src_id', 'asset_edges', ['src_id'])

    # 3. New 0002 tables (includes artifacts, traffic_interactions, chat_sessions
    # referenced by altered tables below).
    op.create_table(
        'artifacts',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('filename', sa.String(512), nullable=True),
        sa.Column('mime_type', sa.String(128), nullable=False, server_default=sa.text("'application/octet-stream'")),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('compressed_size', sa.Integer(), nullable=True),
        sa.Column('encoding', sa.String(16), nullable=False, server_default=sa.text("'identity'")),
        sa.Column('storage', sa.String(16), nullable=False),
        sa.Column('storage_uri', sa.Text(), nullable=True),
        sa.Column('contains_sensitive', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('redacted', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('retention_class', sa.String(16), nullable=False, server_default=sa.text("'standard'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_artifacts_engagement_created', 'artifacts', ['engagement_id', 'created_at'])
    op.create_index('ix_artifacts_sha256', 'artifacts', ['sha256'])

    op.create_table(
        'artifact_blobs',
        sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
    )

    op.create_table(
        'chat_sessions',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('title', sa.String(256), nullable=False, server_default=sa.text("'New chat'")),
        sa.Column('mode', sa.String(16), nullable=False, server_default=sa.text("'guided'")),
        sa.Column('llm_profile_id', sa.String(64), sa.ForeignKey('llm_profiles.id', ondelete='SET NULL'), nullable=True),
        sa.Column('sandbox_id', sa.String(128), nullable=True),
        sa.Column('archived', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_chat_sessions_archived_updated', 'chat_sessions', ['archived', 'updated_at'])
    op.create_index('ix_chat_sessions_engagement_updated', 'chat_sessions', ['engagement_id', 'updated_at'])

    op.create_table(
        'traffic_interactions',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('tool_execution_id', sa.String(36), sa.ForeignKey('tool_executions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('proxy_task_tag', sa.String(64), nullable=True),
        sa.Column('method', sa.String(16), nullable=False),
        sa.Column('scheme', sa.String(8), nullable=False),
        sa.Column('host', sa.String(255), nullable=False),
        sa.Column('port', sa.Integer(), nullable=False),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('status_code', sa.Integer(), nullable=True),
        sa.Column('req_headers', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('res_headers', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('req_body_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('res_body_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('req_truncated', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('res_truncated', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('duration_ms', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_traffic_engagement_id', 'traffic_interactions', ['engagement_id', 'id'])
    op.create_index('ix_traffic_host_id', 'traffic_interactions', ['host', 'id'])
    op.create_index('ix_traffic_status_code', 'traffic_interactions', ['status_code'])
    op.create_index('ix_traffic_tool_execution_id', 'traffic_interactions', ['tool_execution_id'])

    op.create_table(
        'worker_steps',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=True),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='CASCADE'), nullable=True),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=True),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('step_index', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('tool_name', sa.String(128), nullable=True),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('args_digest', sa.String(64), nullable=True),
        sa.Column('duration_ms', sa.Float(), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_worker_steps_engagement_id', 'worker_steps', ['engagement_id', 'id'])
    op.create_index('ix_worker_steps_session_id', 'worker_steps', ['session_id', 'id'])
    op.create_index('uq_worker_steps_intent_step', 'worker_steps', ['intent_id', 'step_index'], unique=True, sqlite_where=sa.text('intent_id IS NOT NULL'))

    op.create_table(
        'task_plans',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('step_key', sa.String(64), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(300), nullable=False),
        sa.Column('status', sa.String(24), nullable=False, server_default=sa.text("'pending'")),
        sa.Column('depends_on_keys', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('completed_fact_ids', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('engagement_id', 'step_key', name='uq_task_plans_engagement_step'),
    )
    op.create_index('ix_task_plans_engagement_position', 'task_plans', ['engagement_id', 'position'])

    op.create_table(
        'chat_messages',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('role', sa.String(16), nullable=False),
        sa.Column('content', sa.Text(), nullable=True),
        sa.Column('payload', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_chat_messages_session_id', 'chat_messages', ['session_id', 'id'])

    op.create_table(
        'chat_runs',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('prompt_message_id', sa.Integer(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('uq_one_active_run_per_session', 'chat_runs', ['session_id'], unique=True, sqlite_where=sa.text("status IN ('queued', 'running')"))

    op.create_table(
        'finding_evidence',
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('evidence_id', sa.String(36), sa.ForeignKey('evidence.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_finding_evidence_evidence', 'finding_evidence', ['evidence_id'])

    op.create_table(
        'activity_events',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('session_id', sa.String(36), nullable=True),
        sa.Column('kind', sa.String(48), nullable=False),
        sa.Column('actor', sa.String(64), nullable=False, server_default=sa.text("'system'")),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('payload', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_activity_events_engagement_id', 'activity_events', ['engagement_id', 'id'])
    op.create_index('ix_activity_events_session_id', 'activity_events', ['session_id', 'id'])

    op.create_table(
        'audit_log',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('actor', sa.String(128), nullable=False),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('target_type', sa.String(64), nullable=True),
        sa.Column('target_id', sa.String(64), nullable=True),
        sa.Column('remote_ip', sa.String(64), nullable=True),
        sa.Column('diff_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_audit_log_action_created', 'audit_log', ['action', 'created_at'])
    op.create_index('ix_audit_log_created_at', 'audit_log', ['created_at'])

    op.create_table(
        'finding_retests',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('conclusion', sa.String(24), nullable=True),
        sa.Column('context_note', sa.Text(), nullable=True),
        sa.Column('constraints_text', sa.Text(), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='SET NULL'), nullable=True),
        sa.Column('run_id', sa.String(36), nullable=True),
        sa.Column('llm_profile_id', sa.String(64), nullable=True),
        sa.Column('evidence_ids', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('client_request_id', sa.String(64), nullable=True),
    )
    op.create_index('ix_finding_retests_finding_created', 'finding_retests', ['finding_id', 'created_at'])
    op.create_index('uq_finding_retests_client_request_id', 'finding_retests', ['client_request_id'], unique=True, sqlite_where=sa.text('client_request_id IS NOT NULL'))
    op.create_index('uq_finding_retests_running_finding', 'finding_retests', ['finding_id'], unique=True, sqlite_where=sa.text("status = 'running'"))

    op.create_table(
        'mcp_servers',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('transport', sa.String(16), nullable=False),
        sa.Column('command', sa.String(512), nullable=True),
        sa.Column('args', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('env_json', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('url', sa.String(1024), nullable=True),
        sa.Column('headers_ciphertext', sa.Text(), nullable=True),
        sa.Column('env_ciphertext', sa.Text(), nullable=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('task_scoped', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('trust', sa.String(24), nullable=False, server_default=sa.text("'unreviewed'")),
        sa.Column('last_status', sa.String(24), nullable=False, server_default=sa.text("'stopped'")),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('tools_cache', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column('last_connected_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )

    op.create_table(
        'role_configs',
        sa.Column('role', sa.String(32), primary_key=True, nullable=False),
        sa.Column('system_prompt', sa.Text(), nullable=False),
        sa.Column('prompt_is_custom', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('llm_profile_id', sa.String(64), sa.ForeignKey('llm_profiles.id', ondelete='SET NULL'), nullable=True),
        sa.Column('max_steps', sa.Integer(), nullable=True),
        sa.Column('temperature', sa.Float(), nullable=True),
        sa.Column('extra', sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        'custom_tools',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(64), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('category', sa.String(64), nullable=False, server_default=sa.text("'custom'")),
        sa.Column('executable', sa.String(255), nullable=False),
        sa.Column('argv_template', sa.JSON(), nullable=False),
        sa.Column('input_schema', sa.JSON(), nullable=False),
        sa.Column('timeout_s', sa.Float(), nullable=False, server_default=sa.text('120')),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )

    op.create_table(
        'admin_users',
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('username', sa.String(64), nullable=False),
        sa.Column('password_hash', sa.Text(), nullable=False),
        sa.Column('token_version', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('username'),
        sa.CheckConstraint('id = 1', name='ck_admin_users_single_row'),
    )

    op.create_table(
        'auth_sessions',
        sa.Column('token_hash', sa.String(64), primary_key=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('admin_users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('csrf_secret', sa.String(64), nullable=False),
        sa.Column('token_version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('remote_ip', sa.String(64), nullable=True),
    )
    op.create_index('ix_auth_sessions_expires_at', 'auth_sessions', ['expires_at'])

    op.create_table(
        'app_settings',
        sa.Column('key', sa.String(64), primary_key=True, nullable=False),
        sa.Column('value_json', sa.JSON(), nullable=False),
        sa.Column('is_secret', sa.Boolean(), nullable=False, server_default=sa.text('0')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        'llm_call_records',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('session_id', sa.String(36), nullable=True),
        sa.Column('intent_id', sa.String(36), nullable=True),
        sa.Column('role', sa.String(32), nullable=False),
        sa.Column('llm_profile_id', sa.String(64), nullable=True),
        sa.Column('model', sa.String(256), nullable=False),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('request_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('response_artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', ondelete='SET NULL'), nullable=True),
        sa.Column('tool_calls', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('latency_ms', sa.Float(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_llm_call_records_engagement_id', 'llm_call_records', ['engagement_id'])

    op.create_table(
        'steering_actions',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(36), sa.ForeignKey('chat_sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('engagement_id', sa.String(36), nullable=True),
        sa.Column('status', sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column('action_json', sa.JSON(), nullable=False),
        sa.Column('result_summary', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_steering_actions_engagement_id', 'steering_actions', ['engagement_id'])
    op.create_index('ix_steering_actions_session_status', 'steering_actions', ['session_id', 'status'])

    op.create_table(
        'trusted_rules',
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tool_name', sa.String(128), nullable=True),
        sa.Column('rule_type', sa.String(24), nullable=False),
        sa.Column('rule_value', sa.String(255), nullable=False),
        sa.Column('created_by', sa.String(64), nullable=False, server_default=sa.text("'operator'")),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_trusted_rules_engagement_id', 'trusted_rules', ['engagement_id'])
    op.create_index('uq_trusted_rules_scope_rule', 'trusted_rules', ['engagement_id', 'rule_type', 'rule_value'], unique=True)

    op.create_table(
        'engagement_assets',
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('asset_node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('in_scope', sa.Boolean(), nullable=False, server_default=sa.text('1')),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_engagement_assets_asset_node_id', 'engagement_assets', ['asset_node_id'])

    # 4. Remaining table alterations and backfills.
    with op.batch_alter_table('goals', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', name='fk_goals_engagement_id', ondelete='CASCADE'), nullable=True))
        batch_op.add_column(sa.Column('priority', sa.Integer(), nullable=False, server_default=sa.text('5')))
        batch_op.add_column(sa.Column('proven_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('proven_by', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('position', sa.Integer(), nullable=False, server_default=sa.text('0')))
    op.create_index('ix_goals_engagement_status', 'goals', ['engagement_id', 'status'])
    _backfill_goals(bind)

    with op.batch_alter_table('intents', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('completed_summary', sa.Text(), nullable=True))
    op.create_index('ix_intents_eng_status_priority_created', 'intents', ['engagement_id', 'status', 'priority', 'created_at'])

    with op.batch_alter_table('facts', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('retracted_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('retracted_by', sa.String(128), nullable=True))
        batch_op.add_column(sa.Column('superseded_by_id', sa.String(36), sa.ForeignKey('facts.id', name='fk_facts_superseded_by_id', ondelete='SET NULL'), nullable=True))
        batch_op.add_column(sa.Column('importance', sa.Integer(), nullable=False, server_default=sa.text('5')))
        batch_op.add_column(sa.Column('provenance', sa.String(24), nullable=False, server_default=sa.text("'agent_reported'")))
    op.create_index('ix_facts_engagement_retracted', 'facts', ['engagement_id', 'retracted_at'])

    with op.batch_alter_table('findings', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('vuln_type', sa.String(64), nullable=True))
        batch_op.add_column(sa.Column('remediation', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('reproduction_steps', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('cvss_score', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('retest_status', sa.String(24), nullable=True))
        batch_op.add_column(sa.Column('standalone_note', sa.Text(), nullable=True))
    op.create_index('ix_findings_engagement_status', 'findings', ['engagement_id', 'status'])
    op.create_index('ix_findings_status_severity', 'findings', ['status', 'severity'])

    with op.batch_alter_table('evidence', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', name='fk_evidence_artifact_id', ondelete='SET NULL'), nullable=True))
        batch_op.add_column(sa.Column('traffic_interaction_id', sa.Integer(), sa.ForeignKey('traffic_interactions.id', name='fk_evidence_traffic_interaction_id', ondelete='SET NULL'), nullable=True))
        batch_op.add_column(sa.Column('contains_sensitive', sa.Boolean(), nullable=False, server_default=sa.text('0')))

    with op.batch_alter_table('tool_executions', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('artifact_id', sa.String(36), sa.ForeignKey('artifacts.id', name='fk_tool_executions_artifact_id', ondelete='SET NULL'), nullable=True))
        batch_op.add_column(sa.Column('sandbox_id', sa.String(64), nullable=True))
        batch_op.add_column(sa.Column('args_display', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('target_summary', sa.String(512), nullable=True))
        batch_op.add_column(sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', name='fk_tool_executions_engagement_id', ondelete='SET NULL'), nullable=True))
    op.create_index('ix_tool_executions_engagement_created', 'tool_executions', ['engagement_id', 'created_at'])
    _backfill_tool_executions(bind)

    with op.batch_alter_table('tool_approvals', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('engagement_id', sa.String(36), nullable=True))
        batch_op.add_column(sa.Column('safety_class', sa.String(24), nullable=True))
        batch_op.add_column(sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('decided_via', sa.String(16), nullable=True))
    op.create_index('ix_tool_approvals_engagement_id', 'tool_approvals', ['engagement_id'])
    op.create_index('ix_tool_approvals_pending_status', 'tool_approvals', ['status'], sqlite_where=sa.text("status = 'pending'"))
    _expire_stale_approvals(bind)

    with op.batch_alter_table('llm_profiles', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('provider_type', sa.String(32), nullable=False, server_default=sa.text("'openai_compatible'")))
        batch_op.add_column(sa.Column('protocol', sa.String(16), nullable=False, server_default=sa.text("'openai'")))
        batch_op.add_column(sa.Column('api_key_ciphertext', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('api_key_nonce', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('api_key_last4', sa.String(8), nullable=True))
        batch_op.add_column(sa.Column('is_default', sa.Boolean(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('is_planner_default', sa.Boolean(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('is_worker_default', sa.Boolean(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1')))
    op.create_index('uq_llm_profiles_is_default', 'llm_profiles', ['is_default'], unique=True, sqlite_where=sa.text('is_default = 1'))
    op.create_index('uq_llm_profiles_is_planner_default', 'llm_profiles', ['is_planner_default'], unique=True, sqlite_where=sa.text('is_planner_default = 1'))
    op.create_index('uq_llm_profiles_is_worker_default', 'llm_profiles', ['is_worker_default'], unique=True, sqlite_where=sa.text('is_worker_default = 1'))

    with op.batch_alter_table('llm_usage_events', recreate="always") as batch_op:
        batch_op.add_column(sa.Column('engagement_id', sa.String(36), nullable=True))
        batch_op.add_column(sa.Column('role', sa.String(32), nullable=True))
        batch_op.add_column(sa.Column('cache_read_tokens', sa.Integer(), nullable=False, server_default=sa.text('0')))
        batch_op.add_column(sa.Column('llm_call_id', sa.String(36), nullable=True))
    op.create_index('ix_llm_usage_events_engagement_id', 'llm_usage_events', ['engagement_id'])
    op.create_index('ix_llm_usage_events_llm_call_id', 'llm_usage_events', ['llm_call_id'])

    # Explicit reverse indexes for asset anchor tables.
    op.create_index("ix_intent_assets_asset", "intent_assets", ["asset_node_id"])
    op.create_index("ix_fact_assets_asset", "fact_assets", ["asset_node_id"])
    op.create_index("ix_finding_assets_asset", "finding_assets", ["asset_node_id"])

    # 5. FTS5 tables and triggers (rebuilt after batch table recreation).
    if _has_fts5(bind):
        create_facts_fts(bind, drop_existing=True)
        _reindex_facts_fts(bind)
        create_worker_steps_fts(bind, drop_existing=True)


def downgrade() -> None:
    bind = op.get_bind()
    drop_worker_steps_fts(bind)
    drop_facts_fts(bind)
    op.drop_index('ix_intent_assets_asset', table_name='intent_assets')
    op.drop_index('ix_fact_assets_asset', table_name='fact_assets')
    op.drop_index('ix_finding_assets_asset', table_name='finding_assets')
    op.drop_index('ix_llm_usage_events_engagement_id', table_name='llm_usage_events')
    op.drop_index('ix_llm_usage_events_llm_call_id', table_name='llm_usage_events')
    with op.batch_alter_table('llm_usage_events', recreate="always") as batch_op:
        batch_op.drop_column('engagement_id')
        batch_op.drop_column('role')
        batch_op.drop_column('cache_read_tokens')
        batch_op.drop_column('llm_call_id')
    op.drop_index('uq_llm_profiles_is_default', table_name='llm_profiles')
    op.drop_index('uq_llm_profiles_is_planner_default', table_name='llm_profiles')
    op.drop_index('uq_llm_profiles_is_worker_default', table_name='llm_profiles')
    with op.batch_alter_table('llm_profiles', recreate="always") as batch_op:
        batch_op.drop_column('provider_type')
        batch_op.drop_column('protocol')
        batch_op.drop_column('api_key_ciphertext')
        batch_op.drop_column('api_key_nonce')
        batch_op.drop_column('api_key_last4')
        batch_op.drop_column('is_default')
        batch_op.drop_column('is_planner_default')
        batch_op.drop_column('is_worker_default')
        batch_op.drop_column('enabled')
    op.drop_index('ix_tool_approvals_engagement_id', table_name='tool_approvals')
    op.drop_index('ix_tool_approvals_pending_status', table_name='tool_approvals')
    with op.batch_alter_table('tool_approvals', recreate="always") as batch_op:
        batch_op.drop_column('engagement_id')
        batch_op.drop_column('safety_class')
        batch_op.drop_column('expires_at')
        batch_op.drop_column('decided_via')
    op.drop_index('ix_tool_executions_engagement_created', table_name='tool_executions')
    with op.batch_alter_table('tool_executions', recreate="always") as batch_op:
        batch_op.drop_column('artifact_id')
        batch_op.drop_column('sandbox_id')
        batch_op.drop_column('args_display')
        batch_op.drop_column('target_summary')
        batch_op.drop_column('engagement_id')
    with op.batch_alter_table('evidence', recreate="always") as batch_op:
        batch_op.drop_column('artifact_id')
        batch_op.drop_column('traffic_interaction_id')
        batch_op.drop_column('contains_sensitive')
    op.drop_index('ix_findings_engagement_status', table_name='findings')
    op.drop_index('ix_findings_status_severity', table_name='findings')
    with op.batch_alter_table('findings', recreate="always") as batch_op:
        batch_op.drop_column('vuln_type')
        batch_op.drop_column('remediation')
        batch_op.drop_column('reproduction_steps')
        batch_op.drop_column('cvss_score')
        batch_op.drop_column('retest_status')
        batch_op.drop_column('standalone_note')
    op.drop_index('ix_facts_engagement_retracted', table_name='facts')
    with op.batch_alter_table('facts', recreate="always") as batch_op:
        batch_op.drop_column('retracted_at')
        batch_op.drop_column('retracted_by')
        batch_op.drop_column('superseded_by_id')
        batch_op.drop_column('importance')
        batch_op.drop_column('provenance')
    op.drop_index('ix_intents_eng_status_priority_created', table_name='intents')
    with op.batch_alter_table('intents', recreate="always") as batch_op:
        batch_op.drop_column('lease_expires_at')
        batch_op.drop_column('heartbeat_at')
        batch_op.drop_column('completed_summary')
    op.drop_index('ix_goals_engagement_status', table_name='goals')
    with op.batch_alter_table('goals', recreate="always") as batch_op:
        batch_op.drop_column('engagement_id')
        batch_op.drop_column('priority')
        batch_op.drop_column('proven_at')
        batch_op.drop_column('proven_by')
        batch_op.drop_column('position')
    op.drop_index('ix_asset_edges_dst_id', table_name='asset_edges')
    op.drop_index('ix_asset_edges_src_id', table_name='asset_edges')
    with op.batch_alter_table('asset_edges', recreate="always") as batch_op:
        batch_op.drop_column('company')
    op.drop_index('ix_asset_nodes_company_node_type', table_name='asset_nodes')
    op.drop_index('uq_asset_nodes_company_type_value', table_name='asset_nodes')
    with op.batch_alter_table('asset_nodes', recreate="always") as batch_op:
        batch_op.drop_column('company')
        batch_op.drop_column('in_scope')
        batch_op.drop_column('last_seen_at')
    op.create_index("uq_asset_nodes_type_value", "asset_nodes", ["node_type", "value"], unique=True)
    op.drop_index('ix_engagements_status_archived', table_name='engagements')
    op.drop_index('uq_engagements_client_request_id', table_name='engagements')
    with op.batch_alter_table('engagements', recreate="always") as batch_op:
        batch_op.drop_column('company')
        batch_op.drop_column('objective')
        batch_op.drop_column('rules_of_engagement')
        batch_op.drop_column('mode')
        batch_op.drop_column('concurrency')
        batch_op.drop_column('network_mode')
        batch_op.drop_column('sandbox_image')
        batch_op.drop_column('scope_json')
        batch_op.drop_column('config_json')
        batch_op.drop_column('status_reason')
        batch_op.drop_column('state_version')
        batch_op.drop_column('lease_owner')
        batch_op.drop_column('heartbeat_at')
        batch_op.drop_column('archived_at')
        batch_op.drop_column('client_request_id')
        batch_op.drop_column('tokens_used')
        batch_op.drop_column('cost_usd')
        batch_op.drop_column('token_budget')
        batch_op.drop_column('cost_budget_usd')
        batch_op.drop_column('time_budget_s')
    op.drop_table('engagement_assets')
    op.drop_table('trusted_rules')
    op.drop_table('steering_actions')
    op.drop_table('llm_call_records')
    op.drop_table('app_settings')
    op.drop_table('auth_sessions')
    op.drop_table('admin_users')
    op.drop_table('custom_tools')
    op.drop_table('role_configs')
    op.drop_table('mcp_servers')
    op.drop_table('finding_retests')
    op.drop_table('audit_log')
    op.drop_table('activity_events')
    op.drop_table('finding_evidence')
    op.drop_table('chat_runs')
    op.drop_table('chat_messages')
    op.drop_table('task_plans')
    op.drop_table('worker_steps')
    op.drop_table('traffic_interactions')
    op.drop_table('chat_sessions')
    op.drop_table('artifact_blobs')
    op.drop_table('artifacts')
    if _has_fts5(bind):
        create_facts_fts(bind, drop_existing=True)
        _reindex_facts_fts(bind)
