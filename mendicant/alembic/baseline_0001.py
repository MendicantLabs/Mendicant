"""Frozen SQLAlchemy MetaData snapshot for 0001_sqlite_baseline.

Standalone DDL definition of the 21 baseline ORM tables at revision
0001_sqlite_baseline. Never import live ORM models into baseline migrations.
Generated once from the baseline metadata and kept immutable.
"""

from __future__ import annotations

import sqlalchemy as sa

def build_baseline_metadata() -> sa.MetaData:
    """Return a fresh MetaData containing only the frozen 0001 tables."""
    md = sa.MetaData()
    tables = {}
    # agents
    tables['agents'] = sa.Table(
        'agents', md,
        sa.Column('name', sa.String(128), primary_key=True, nullable=False),
        sa.Column('role', sa.String(64), nullable=False),
        sa.Column('system_prompt', sa.Text(), nullable=False),
        sa.Column('llm_profile_id', sa.String(128), nullable=True),
        sa.Column('allowed_mcp_categories', sa.JSON(), nullable=False),
        sa.Column('skill_tags', sa.JSON(), nullable=False),
        sa.Column('graph_permissions', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_agents_status', 'status'),
    )
    # asset_edges
    tables['asset_edges'] = sa.Table(
        'asset_edges', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('src_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('dst_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('edge_type', sa.String(64), nullable=False),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('uq_asset_edges_src_dst_type', 'src_id', 'dst_id', 'edge_type', unique=True),
    )
    # asset_nodes
    tables['asset_nodes'] = sa.Table(
        'asset_nodes', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('node_type', sa.String(32), nullable=False),
        sa.Column('value', sa.String(512), nullable=False),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('source_intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_asset_nodes_node_type', 'node_type'),
        sa.Index('uq_asset_nodes_type_value', 'node_type', 'value', unique=True),
    )
    # engagements
    tables['engagements'] = sa.Table(
        'engagements', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(256), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('retention_policy', sa.JSON(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_engagements_status', 'status'),
    )
    # evidence
    tables['evidence'] = sa.Table(
        'evidence', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), nullable=True),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('tool_name', sa.String(128), nullable=False),
        sa.Column('source', sa.String(256), nullable=True),
        sa.Column('acquired_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sha256', sa.String(64), nullable=True),
        sa.Column('retention', sa.String(32), nullable=False),
        sa.Column('ref', sa.String(1024), nullable=True),
        sa.Column('content_preview', sa.Text(), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_evidence_correlation_id', 'correlation_id'),
        sa.Index('ix_evidence_engagement_id', 'engagement_id'),
        sa.Index('ix_evidence_finding_id', 'finding_id'),
        sa.Index('ix_evidence_intent_id', 'intent_id'),
    )
    # exploration_edges
    tables['exploration_edges'] = sa.Table(
        'exploration_edges', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('src_type', sa.String(16), nullable=False),
        sa.Column('src_id', sa.String(36), nullable=False),
        sa.Column('dst_type', sa.String(16), nullable=False),
        sa.Column('dst_id', sa.String(36), nullable=False),
        sa.Column('relation', sa.String(24), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_exploration_edges_dst', 'dst_type', 'dst_id'),
        sa.Index('ix_exploration_edges_engagement_id', 'engagement_id'),
        sa.Index('ix_exploration_edges_engagement_relation', 'engagement_id', 'relation'),
        sa.Index('uq_exploration_edge', 'src_type', 'src_id', 'dst_type', 'dst_id', 'relation', unique=True),
    )
    # fact_assets
    tables['fact_assets'] = sa.Table(
        'fact_assets', md,
        sa.Column('fact_id', sa.String(36), sa.ForeignKey('facts.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('asset_node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # facts
    tables['facts'] = sa.Table(
        'facts', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('statement', sa.Text(), nullable=False),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('source_intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_facts_engagement_created', 'engagement_id', 'created_at'),
        sa.Index('ix_facts_engagement_id', 'engagement_id'),
        sa.Index('ix_facts_source_intent_id', 'source_intent_id'),
    )
    # finding_assets
    tables['finding_assets'] = sa.Table(
        'finding_assets', md,
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('asset_node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # findings
    tables['findings'] = sa.Table(
        'findings', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='SET NULL'), nullable=True),
        sa.Column('title', sa.String(512), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('severity', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('verified_by', sa.String(128), nullable=True),
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('verification_id', sa.String(36), sa.ForeignKey('verification_records.id', name='fk_findings_verification_id', ondelete='SET NULL'), nullable=True),
        sa.Column('retracted_by', sa.String(128), nullable=True),
        sa.Column('retraction_reason', sa.Text(), nullable=True),
        sa.Column('retracted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('supersedes_id', sa.String(36), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_findings_engagement_id', 'engagement_id'),
        sa.Index('ix_findings_intent_id', 'intent_id'),
        sa.Index('ix_findings_severity', 'severity'),
        sa.Index('ix_findings_status', 'status'),
    )
    # goals
    tables['goals'] = sa.Table(
        'goals', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('parent_id', sa.String(36), sa.ForeignKey('goals.id', ondelete='SET NULL'), nullable=True),
        sa.Column('title', sa.String(512), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('completion_criteria', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_goals_parent_id', 'parent_id'),
        sa.Index('ix_goals_status', 'status'),
    )
    # intent_assets
    tables['intent_assets'] = sa.Table(
        'intent_assets', md,
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('asset_node_id', sa.String(36), sa.ForeignKey('asset_nodes.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # intents
    tables['intents'] = sa.Table(
        'intents', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('goal_id', sa.String(36), sa.ForeignKey('goals.id', ondelete='SET NULL'), nullable=True),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('instruction', sa.Text(), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('worker_id', sa.String(128), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.Column('skill_tags', sa.JSON(), nullable=False),
        sa.Column('allowed_mcp_categories', sa.JSON(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_intents_claim', 'status', 'priority', 'created_at'),
        sa.Index('ix_intents_correlation_id', 'correlation_id'),
        sa.Index('ix_intents_engagement_id', 'engagement_id'),
        sa.Index('ix_intents_goal_id', 'goal_id'),
    )
    # llm_pools
    tables['llm_pools'] = sa.Table(
        'llm_pools', md,
        sa.Column('id', sa.String(64), primary_key=True, nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('strategy', sa.String(32), nullable=False),
        sa.Column('members', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )
    # llm_profiles
    tables['llm_profiles'] = sa.Table(
        'llm_profiles', md,
        sa.Column('id', sa.String(64), primary_key=True, nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('provider', sa.String(64), nullable=False),
        sa.Column('model', sa.String(192), nullable=False),
        sa.Column('base_url', sa.String(512), nullable=True),
        sa.Column('api_key_env', sa.String(128), nullable=True),
        sa.Column('secret_ref', sa.String(256), nullable=True),
        sa.Column('temperature', sa.Float(), nullable=True),
        sa.Column('max_tokens', sa.Integer(), nullable=True),
        sa.Column('timeout_s', sa.Float(), nullable=False),
        sa.Column('max_concurrent', sa.Integer(), nullable=False),
        sa.Column('context_window_k', sa.Integer(), nullable=True),
        sa.Column('keep_alive', sa.String(32), nullable=True),
        sa.Column('extra_params', sa.JSON(), nullable=False),
        sa.Column('health', sa.String(16), nullable=False),
        sa.Column('cooldown_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )
    # llm_usage_events
    tables['llm_usage_events'] = sa.Table(
        'llm_usage_events', md,
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('profile_id', sa.String(64), nullable=False),
        sa.Column('pool_id', sa.String(64), nullable=True),
        sa.Column('agent_name', sa.String(128), nullable=True),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('ok', sa.Boolean(), nullable=False),
        sa.Column('error_class', sa.String(32), nullable=True),
        sa.Column('input_tokens', sa.Integer(), nullable=False),
        sa.Column('output_tokens', sa.Integer(), nullable=False),
        sa.Column('cached_tokens', sa.Integer(), nullable=False),
        sa.Column('latency_ms', sa.Float(), nullable=False),
        sa.Column('cost_usd', sa.Float(), nullable=True),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_llm_usage_events_agent_created', 'agent_name', 'created_at'),
        sa.Index('ix_llm_usage_events_correlation_id', 'correlation_id'),
        sa.Index('ix_llm_usage_events_profile_created', 'profile_id', 'created_at'),
    )
    # skill_governance
    tables['skill_governance'] = sa.Table(
        'skill_governance', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('version', sa.String(64), nullable=False),
        sa.Column('origin', sa.String(256), nullable=False),
        sa.Column('trust', sa.String(32), nullable=False),
        sa.Column('permissions', sa.JSON(), nullable=False),
        sa.Column('source', sa.String(256), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('name'),
    )
    # steering_events
    tables['steering_events'] = sa.Table(
        'steering_events', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('operator_input', sa.Text(), nullable=False),
        sa.Column('classification', sa.String(32), nullable=False),
        sa.Column('action', sa.JSON(), nullable=False),
        sa.Column('confirmed', sa.Boolean(), nullable=False),
        sa.Column('applied', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_steering_events_confirmed_created', 'confirmed', 'created_at'),
    )
    # tool_approvals
    tables['tool_approvals'] = sa.Table(
        'tool_approvals', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('tool_name', sa.String(128), nullable=False),
        sa.Column('args', sa.JSON(), nullable=False),
        sa.Column('args_sha256', sa.String(64), nullable=True),
        sa.Column('policy_revision', sa.Integer(), nullable=True),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('metadata', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('decided_by', sa.String(128), nullable=True),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_tool_approvals_correlation_id', 'correlation_id'),
        sa.Index('ix_tool_approvals_status', 'status'),
    )
    # tool_executions
    tables['tool_executions'] = sa.Table(
        'tool_executions', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('intent_id', sa.String(36), sa.ForeignKey('intents.id', ondelete='SET NULL'), nullable=True),
        sa.Column('approval_id', sa.String(36), sa.ForeignKey('tool_approvals.id', ondelete='SET NULL'), nullable=True),
        sa.Column('tool_name', sa.String(128), nullable=False),
        sa.Column('args', sa.JSON(), nullable=False),
        sa.Column('duration_ms', sa.Float(), nullable=False),
        sa.Column('exit_status', sa.String(16), nullable=False),
        sa.Column('blocked_by_scope', sa.Boolean(), nullable=False),
        sa.Column('correlation_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_tool_executions_correlation_id', 'correlation_id'),
        sa.Index('ix_tool_executions_intent_id', 'intent_id'),
    )
    # verification_records
    tables['verification_records'] = sa.Table(
        'verification_records', md,
        sa.Column('id', sa.String(36), primary_key=True, nullable=False),
        sa.Column('finding_id', sa.String(36), sa.ForeignKey('findings.id', ondelete='CASCADE'), nullable=False),
        sa.Column('engagement_id', sa.String(36), sa.ForeignKey('engagements.id', ondelete='SET NULL'), nullable=True),
        sa.Column('reviewer', sa.String(128), nullable=False),
        sa.Column('method', sa.String(32), nullable=False),
        sa.Column('evidence_ids', sa.JSON(), nullable=False),
        sa.Column('claim_sha256', sa.String(64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Index('ix_verification_records_engagement_id', 'engagement_id'),
        sa.Index('ix_verification_records_finding_id', 'finding_id'),
    )
    return md


METADATA = build_baseline_metadata()
metadata = METADATA