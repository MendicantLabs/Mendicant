"""SQLAlchemy 2.0 async models for the Mendicant schema.

Implements PRD Part 4.1 table groups:
- Agent and LLM Config: llm_profiles, llm_pools
- Safety and Telemetry: llm_usage_events
- Asset Graph: asset_nodes, asset_edges (Phase 2)
- Exploration Graph: goals, intents, findings, evidence (Phase 2)
- Atomic Intent Queue: intents (Phase 2)
- Safety: tool_approvals, tool_executions (Phase 2)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class LLMProfile(TimestampMixin, Base):
    """FR-3.1 / FR-3.2 / FR-3.3: reusable named LLM profile."""

    __tablename__ = "llm_profiles"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(192), nullable=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    api_key_env: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    secret_ref: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    temperature: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    timeout_s: Mapped[float] = mapped_column(Float, nullable=False, default=300.0)
    max_concurrent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Keyless native Ollama support (FR-3.3).
    context_window_k: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    keep_alive: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Open-ended provider parameters without schema churn.
    extra_params: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    # Live health mirrored from llmpool cooldown state (ephemeral, refreshed in place).
    health: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    cooldown_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="openai_compatible", server_default=text("'openai_compatible'")
    )
    protocol: Mapped[str] = mapped_column(
        String(32), nullable=False, default="openai_chat", server_default=text("'openai_chat'")
    )
    auth_method: Mapped[str] = mapped_column(
        String(32), nullable=False, default="none", server_default=text("'none'")
    )
    reasoning_effort: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    reasoning_budget_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    api_key_ciphertext: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    api_key_nonce: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    api_key_last4: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    is_planner_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    is_worker_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))

    __table_args__ = (
        Index("uq_llm_profiles_is_default", "is_default", unique=True, sqlite_where=text("is_default = 1")),
        Index(
            "uq_llm_profiles_is_planner_default",
            "is_planner_default",
            unique=True,
            sqlite_where=text("is_planner_default = 1"),
        ),
        Index(
            "uq_llm_profiles_is_worker_default",
            "is_worker_default",
            unique=True,
            sqlite_where=text("is_worker_default = 1"),
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<LLMProfile {self.id} ({self.provider}/{self.model})>"


class LLMPool(TimestampMixin, Base):
    """FR-3.4: ordered failover pool with automatic cooldown."""

    __tablename__ = "llm_pools"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    strategy: Mapped[str] = mapped_column(String(32), nullable=False, default="failover")
    # Ordered list of llm_profiles.id, highest priority first.
    members: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<LLMPool {self.id} strategy={self.strategy} members={len(self.members)}>"


class LLMUsageEvent(Base):
    """Immutable audit log of LLM calls (FR in Part 4.1 Safety and Telemetry)."""

    __tablename__ = "llm_usage_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pool_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    agent_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    ok: Mapped[bool] = mapped_column(nullable=False, default=True)
    error_class: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    #: FR-8.02: NULL means the provider reported no cost estimate; unknown
    #: must never be presented as zero.
    cost_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    #: FR-8.01 correlation id; FR-8.03 the recorded profile_id/provider is
    #: the ACTUAL destination served, not the configured preference.
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    engagement_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    role: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    cache_read_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    llm_call_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)

    __table_args__ = (
        Index("ix_llm_usage_events_profile_created", "profile_id", "created_at"),
        Index("ix_llm_usage_events_agent_created", "agent_name", "created_at"),
    )


# ---------------------------------------------------------------------------
# Phase 2: Asset Graph and Exploration Graph (PRD 4.1).
# ---------------------------------------------------------------------------

#: Asset node types (hosts, domains, subdomains, ports, services, endpoints, credentials).
ASSET_NODE_TYPES = (
    "root_domain",
    "subdomain",
    "domain",
    "ip",
    "host",
    "port",
    "service",
    "app",
    "endpoint",
    "url",
)
#: Intent lifecycle (PRD 1.5 / 4.1). "interrupted" marks work cut short by a
#: restart or emergency stop (FR-7.20/FR-7.22): it is never auto-replayed and
#: never presented as completed. "cancelled" is operator-aborted work.
INTENT_STATUSES = ("queued", "running", "completed", "failed", "retracted", "interrupted", "cancelled")
#: Finding lifecycle. "pending" is an unreviewed observation; "candidate" is a
#: model-proposed finding awaiting review; "verified" requires independent
#: review provenance (FR-7.08/FR-7.09); "retracted" keeps its lineage (FR-7.10).
#: Retracted rows stay in the audit trail but are excluded from Planner and
#: Report Writer queries via indexed predicates (FR-4.6).
FINDING_STATUSES = ("pending", "candidate", "verified", "retracted", "fixed")
FINDING_SEVERITIES = ("critical", "high", "medium", "low", "info")
#: Evidence retention classifications (FR-7.24).
RETENTION_CLASSES = ("ephemeral", "standard", "regulated")


def _uuid() -> str:
    return str(uuid.uuid4())


class Engagement(TimestampMixin, Base):
    """One authorized assessment engagement (FR-7.18).

    Every persisted exploration artifact (intents, findings, evidence,
    approvals, usage rows) carries an engagement_id; repository queries are
    scoped by it so cross-engagement reads and writes are rejected by
    construction.
    """

    __tablename__ = "engagements"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", index=True)
    #: Retention/deletion policy for this engagement's evidence (FR-7.24).
    retention_policy: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    company: Mapped[str] = mapped_column(
        String(256), nullable=False, default="", server_default=text("''")
    )
    objective: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rules_of_engagement: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="guided", server_default=text("'guided'")
    )
    concurrency: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4, server_default=text("4")
    )
    network_mode: Mapped[str] = mapped_column(
        String(24), nullable=False, default="bridge_egress", server_default=text("'bridge_egress'")
    )
    sandbox_image: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    proxy_port: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    scope_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    config_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    status_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    state_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    lease_owner: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    client_request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    tokens_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cost_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    token_budget: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cost_budget_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    time_budget_s: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    policy_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    policy_stopped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    __table_args__ = (
        Index(
            "uq_engagements_proxy_port",
            "proxy_port",
            unique=True,
            sqlite_where=text("proxy_port IS NOT NULL"),
        ),
        Index(
            "uq_engagements_client_request_id",
            "client_request_id",
            unique=True,
            sqlite_where=text("client_request_id IS NOT NULL"),
        ),
        Index("ix_engagements_status_archived", "status", "archived_at"),
    )


class AssetNode(TimestampMixin, Base):
    """Asset Graph node: host, domain, subdomain, port, service, endpoint, credential."""

    __tablename__ = "asset_nodes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    node_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    value: Mapped[str] = mapped_column(String(512), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    source_intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True
    )
    company: Mapped[str] = mapped_column(
        String(256), nullable=False, default="", server_default=text("''")
    )
    in_scope: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("uq_asset_nodes_company_type_value", "company", "node_type", "value", unique=True),
        Index("ix_asset_nodes_company_node_type", "company", "node_type"),
    )


class AssetEdge(TimestampMixin, Base):
    """Typed relationship between two asset nodes."""

    __tablename__ = "asset_edges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    src_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), nullable=False
    )
    dst_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), nullable=False
    )
    edge_type: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    company: Mapped[str] = mapped_column(
        String(256), nullable=False, default="", server_default=text("''")
    )

    __table_args__ = (
        Index("uq_asset_edges_src_dst_type", "src_id", "dst_id", "edge_type", unique=True),
        Index("ix_asset_edges_src_id", "src_id"),
        Index("ix_asset_edges_dst_id", "dst_id"),
    )


class Goal(TimestampMixin, Base):
    """Exploration Graph Goal DAG node with completion criteria (PRD 1.5)."""

    __tablename__ = "goals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    parent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("goals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active", index=True)
    completion_criteria: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("engagements.id", ondelete="CASCADE", name="fk_goals_engagement_id"),
        nullable=True,
    )
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    proven_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    proven_by: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (Index("ix_goals_engagement_status", "engagement_id", "status"),)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Goal {self.id} {self.status} {self.title[:40]!r}>"


class Intent(TimestampMixin, Base):
    """Atomic queue item. Workers claim rows via SQLite UPDATE ... RETURNING."""

    __tablename__ = "intents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    goal_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("goals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    #: Engagement isolation (FR-7.18): null only for pre-Phase-7 legacy rows.
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    instruction: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    #: Higher number = more urgent. Claim order: priority DESC, created_at ASC.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    worker_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    skill_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    allowed_mcp_categories: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: FR-8.01: correlation id linking this intent's bus events, approval,
    #: tool executions and usage rows. Every new intent gets one; NULL only
    #: on pre-Phase-7 legacy rows.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(36), nullable=True, index=True, default=_uuid
    )
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    state_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    plan_step_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_intents_claim", "status", "priority", "created_at"),
        Index(
            "ix_intents_eng_status_priority_created",
            "engagement_id",
            "status",
            "priority",
            "created_at",
        ),
    )


class VerificationRecord(Base):
    """Independent review provenance for one verified finding (FR-7.09).

    `method` is "human" (reviewer "human:<identity>") or "deterministic"
    (reviewer names the validation, e.g. "deterministic:replay-check"). A
    model assertion alone can never create this row: callers must reference
    supporting evidence rows, and synthetic unsupported claims are refused
    (see agents/evidence.py).
    """

    __tablename__ = "verification_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    finding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("findings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reviewer: Mapped[str] = mapped_column(String(128), nullable=False)
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    #: References to the supporting evidence rows (FR-7.09).
    evidence_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: Digest of the verified claim bytes, so the record binds to the exact
    #: wording that was reviewed, not to a later edit (FR-7.14 spirit).
    claim_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Finding(TimestampMixin, Base):
    """Verified (or retracted) finding with severity rating (PRD 4.1)."""

    __tablename__ = "findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    node_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="info", index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    #: FR-7.18 engagement isolation.
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    #: FR-7.09 verification provenance: set only through verify_finding().
    verified_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        # Named so metadata.drop_all can break the findings <->
        # verification_records cycle deterministically.
        ForeignKey("verification_records.id", ondelete="SET NULL", name="fk_findings_verification_id"),
        nullable=True,
    )
    #: FR-7.10 retraction lineage.
    retracted_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    retraction_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retracted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Reference to the record that superseded this one, if any.
    supersedes_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    vuln_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    remediation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reproduction_steps: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cvss_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    retest_status: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    standalone_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_findings_status_severity", "status", "severity"),
        Index("ix_findings_engagement_status", "engagement_id", "status"),
    )


class Evidence(Base):
    """Raw tool output reference linked to a finding and/or intent."""

    __tablename__ = "evidence"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    finding_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("findings.id", ondelete="CASCADE"), nullable=True, index=True
    )
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    #: FR-7.07 provenance: engagement, source, acquisition time, content
    #: digest, retention classification. Evidence missing sha256/source can
    #: never back a verified finding (enforced in agents/evidence.py).
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    acquired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    retention: Mapped[str] = mapped_column(String(32), nullable=False, default="standard")
    ref: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    content_preview: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    #: FR-8.01 correlation id.
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL", name="fk_evidence_artifact_id"), nullable=True
    )
    traffic_interaction_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("traffic_interactions.id", ondelete="SET NULL", name="fk_evidence_traffic_interaction_id"), nullable=True
    )
    contains_sensitive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )


class ToolApproval(Base):
    """HITL approval record (FR-4.5)."""

    __tablename__ = "tool_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    args: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: FR-7.14 approval integrity: digest of the exact args reviewed at
    #: request time, and the policy revision in force. Execution refuses a
    #: digest mismatch or a stale revision, so edited args or drifted policy
    #: invalidate the approval instead of silently widening it.
    args_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    policy_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: FR-8.01 correlation id.
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    #: FR-6.2.6: audit extras such as the field-level edit trail.
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    engagement_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    safety_class: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_via: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    __table_args__ = (
        Index("ix_tool_approvals_pending_status", "status", sqlite_where=text("status = 'pending'")),
    )


class AgentRecord(TimestampMixin, Base):
    """SQLite AgentRegistry row for default and dynamically created agents.

    Persists AgentSpec definitions across restarts (FR-2.4); the runtime
    re-subscribes registered workers to the intent queue on boot.
    """

    __tablename__ = "agents"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    llm_profile_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    allowed_mcp_categories: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    skill_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    graph_permissions: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)


class SteeringEvent(Base):
    """Root-chat steering audit trail (FR-6.1.4).

    One row per classified operator input: what was typed, how the Root
    Orchestrator classified it, the structured action JSON, and whether the
    operator confirmed and the change was applied. Report Writer cites
    confirmed rows in an appendix.
    """

    __tablename__ = "steering_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    operator_input: Mapped[str] = mapped_column(Text, nullable=False)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_steering_events_confirmed_created", "confirmed", "created_at"),
    )


class ToolExecution(Base):
    """Immutable audit log of MCP tool runs (PRD 4.1 Safety and Telemetry)."""

    __tablename__ = "tool_executions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    approval_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("tool_approvals.id", ondelete="SET NULL"), nullable=True
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    args: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    exit_status: Mapped[str] = mapped_column(String(16), nullable=False, default="success")
    exit_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    timed_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    blocked_by_scope: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    diagnostics_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    retrieval_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    source_tool_execution_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey(
            "tool_executions.id",
            ondelete="SET NULL",
            name="fk_tool_executions_source_tool_execution_id",
        ),
        nullable=True,
        index=True,
    )
    #: FR-8.01 correlation id.
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL", name="fk_tool_executions_artifact_id"), nullable=True
    )
    sandbox_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    args_display: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    target_summary: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL", name="fk_tool_executions_engagement_id"), nullable=True
    )

    __table_args__ = (
        Index("ix_tool_executions_engagement_created", "engagement_id", "created_at"),
    )


class SkillGovernance(Base):
    """FR-9.08: documented governance state for installed skills.

    One row per installed skill recording the version, origin, trust
    classification and allowed permissions as last documented. Diffing
    this table against the live catalog powers ``/skills review``
    without executing any skill or tool.
    """

    __tablename__ = "skill_governance"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    origin: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    trust: Mapped[str] = mapped_column(String(32), nullable=False, default="unreviewed")
    permissions: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: Where the documentation came from (config file, "builtin", ...).
    source: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

class InstructionalSkill(TimestampMixin, Base):
    """Operator-managed instructional skill content and governance metadata.

    Purely instructional reference material (SKILL.md / Markdown / JSON / YAML).
    Not registered in ToolCatalog and never injected into agent prompts in this
    release. Distinct from SkillGovernance (tool trust ledger) and CustomTool
    (executable argv definitions).
    """

    __tablename__ = "instructional_skills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    skill_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    format: Mapped[str] = mapped_column(
        String(16), nullable=False, default="markdown", server_default=text("'markdown'")
    )
    origin: Mapped[str] = mapped_column(
        String(256), nullable=False, default="operator", server_default=text("'operator'")
    )
    source_filename: Mapped[str] = mapped_column(
        String(256), nullable=False, default="", server_default=text("''")
    )
    version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=text("''")
    )
    trust: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unreviewed", server_default=text("'unreviewed'"), index=True
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )


# ---------------------------------------------------------------------------
# Two-graph lineage and asset anchors (SQLite baseline 0001_sqlite_baseline).
#
# Two graph domains in ONE SQLite database:
# - Asset graph: asset_nodes / asset_edges (shared, deduplicated by type+value).
# - Exploration graph: goals / intents / facts / findings linked by typed
#   exploration_edges (lineage), anchored to asset graph nodes via join tables.
# ---------------------------------------------------------------------------

EXPLORATION_NODE_TYPES = ("goal", "intent", "fact", "finding")
EXPLORATION_RELATIONS = ("spawns", "derived_from", "yields", "proves")


class Fact(TimestampMixin, Base):
    """Exploration graph fact: an observation established by work, linked by lineage."""

    __tablename__ = "facts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False, index=True
    )
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    retracted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    retracted_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    superseded_by_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("facts.id", ondelete="SET NULL", name="fk_facts_superseded_by_id"), nullable=True
    )
    importance: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    provenance: Mapped[str] = mapped_column(
        String(24), nullable=False, default="agent_reported", server_default=text("'agent_reported'")
    )

    __table_args__ = (
        Index("ix_facts_engagement_created", "engagement_id", "created_at"),
        Index("ix_facts_engagement_retracted", "engagement_id", "retracted_at"),
    )


class ExplorationEdge(Base):
    """Directed lineage edge between exploration graph nodes (polymorphic by type)."""

    __tablename__ = "exploration_edges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False, index=True
    )
    src_type: Mapped[str] = mapped_column(String(16), nullable=False)
    src_id: Mapped[str] = mapped_column(String(36), nullable=False)
    dst_type: Mapped[str] = mapped_column(String(16), nullable=False)
    dst_id: Mapped[str] = mapped_column(String(36), nullable=False)
    relation: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("uq_exploration_edge", "src_type", "src_id", "dst_type", "dst_id", "relation", unique=True),
        Index("ix_exploration_edges_engagement_relation", "engagement_id", "relation"),
        Index("ix_exploration_edges_dst", "dst_type", "dst_id"),
    )


class IntentAsset(Base):
    """Anchor between an exploration intent and an asset graph node."""

    __tablename__ = "intent_assets"

    intent_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="CASCADE"), primary_key=True
    )
    asset_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_intent_assets_asset", "asset_node_id"),)


class FactAsset(Base):
    """Anchor between an exploration fact and an asset graph node."""

    __tablename__ = "fact_assets"

    fact_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("facts.id", ondelete="CASCADE"), primary_key=True
    )
    asset_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_fact_assets_asset", "asset_node_id"),)


class FindingAsset(Base):
    """Anchor between a finding and an asset graph node."""

    __tablename__ = "finding_assets"

    finding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("findings.id", ondelete="CASCADE"), primary_key=True
    )
    asset_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_finding_assets_asset", "asset_node_id"),)


# ---------------------------------------------------------------------------
# M0 platform core tables (PRD 7.3 and 7.9, migration 0002_platform_core).
# ---------------------------------------------------------------------------


class Artifact(Base):
    """Metadata and integrity digest for a stored output body or file."""

    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    filename: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    mime_type: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="application/octet-stream",
        server_default=text("'application/octet-stream'"),
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    compressed_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    encoding: Mapped[str] = mapped_column(
        String(16), nullable=False, default="identity", server_default=text("'identity'")
    )
    storage: Mapped[str] = mapped_column(String(16), nullable=False)
    storage_uri: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    contains_sensitive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    redacted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    retention_class: Mapped[str] = mapped_column(
        String(16), nullable=False, default="standard", server_default=text("'standard'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_artifacts_engagement_created", "engagement_id", "created_at"),
        Index("ix_artifacts_sha256", "sha256"),
    )


class ArtifactBlob(Base):
    """Inline BLOB payload for small database-stored artifacts."""

    __tablename__ = "artifact_blobs"

    artifact_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class FindingEvidence(Base):
    """Many-to-many link between findings and evidence rows."""

    __tablename__ = "finding_evidence"

    finding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("findings.id", ondelete="CASCADE"), primary_key=True
    )
    evidence_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("evidence.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_finding_evidence_evidence", "evidence_id"),)


class WorkerStep(Base):
    """Append-only per-step worker or chat execution trace."""

    __tablename__ = "worker_steps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=True
    )
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="CASCADE"), nullable=True
    )
    session_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    tool_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    args_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    worker_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_worker_steps_engagement_worker", "engagement_id", "worker_id"),
        Index(
            "uq_worker_steps_intent_step",
            "intent_id",
            "step_index",
            unique=True,
            sqlite_where=text("intent_id IS NOT NULL"),
        ),
        Index("ix_worker_steps_session_id", "session_id", "id"),
        Index("ix_worker_steps_engagement_id", "engagement_id", "id"),
    )


class TaskPlan(TimestampMixin, Base):
    """Persistent planner todolist row for an engagement."""

    __tablename__ = "task_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False
    )
    step_key: Mapped[str] = mapped_column(String(64), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending", server_default=text("'pending'")
    )
    depends_on_keys: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True
    )
    completed_fact_ids: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )

    __table_args__ = (
        UniqueConstraint("engagement_id", "step_key", name="uq_task_plans_engagement_step"),
        Index("ix_task_plans_engagement_position", "engagement_id", "position"),
    )


class ChatSession(TimestampMixin, Base):
    """Task, standalone, or retest chat thread."""

    __tablename__ = "chat_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    participant_role: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    participant_subject_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    participant_incarnation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    title: Mapped[str] = mapped_column(
        String(256), nullable=False, default="New chat", server_default=text("'New chat'")
    )
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="guided", server_default=text("'guided'")
    )
    llm_profile_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("llm_profiles.id", ondelete="SET NULL"), nullable=True
    )
    sandbox_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    __table_args__ = (
        Index("ix_chat_sessions_engagement_updated", "engagement_id", "updated_at"),
        Index("ix_chat_sessions_archived_updated", "archived", "updated_at"),
        Index(
            "ix_chat_sessions_participant",
            "engagement_id",
            "participant_role",
            "participant_subject_id",
        ),
    )


class ChatMessage(Base):
    """One message inside a chat session."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_chat_messages_session_id", "session_id", "id"),)


class OversightConversation(TimestampMixin, Base):
    """Durable oversight thread for one logical assessment participant.

    Worker directives cross into execution only through WorkerDirective and an
    incarnation-bound safe checkpoint. Other threads remain tool-free.
    """

    __tablename__ = "oversight_conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "engagement_id",
            "role",
            "subject_id",
            name="uq_oversight_conversation_participant",
        ),
        Index("ix_oversight_conversations_engagement_updated", "engagement_id", "updated_at"),
    )


class OversightMessage(Base):
    """Persistent operator/assistant entry in an oversight conversation."""

    __tablename__ = "oversight_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oversight_conversations.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    delivery_status: Mapped[str] = mapped_column(String(16), nullable=False)
    status_detail: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_oversight_messages_conversation_id", "conversation_id", "created_at", "id"),
        Index("ix_oversight_messages_delivery_status", "delivery_status", "role"),
    )


class WorkerDirective(Base):
    """Durable operator guidance claimed once by a worker incarnation."""

    __tablename__ = "worker_directives"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False
    )
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("oversight_conversations.id", ondelete="CASCADE"), nullable=False
    )
    operator_message_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("oversight_messages.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="recorded", server_default=text("'recorded'")
    )
    target_incarnation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    consumed_incarnation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    status_detail: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    answered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_worker_directives_worker_state", "engagement_id", "worker_id", "state", "created_at", "id"),
        Index("ix_worker_directives_target_state", "target_incarnation_id", "state"),
        Index("ix_worker_directives_conversation", "conversation_id", "created_at", "id"),
    )


class ChatRun(Base):
    """One chat agent run; at most one active run per session via partial index."""

    __tablename__ = "chat_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    prompt_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_one_active_run_per_session",
            "session_id",
            unique=True,
            sqlite_where=text("status IN ('queued', 'running')"),
        ),
    )


class ActivityEvent(Base):
    """Transactional outbox event row for SSE replay and UI updates."""

    __tablename__ = "activity_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    engagement_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    actor: Mapped[str] = mapped_column(
        String(64), nullable=False, default="system", server_default=text("'system'")
    )
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_activity_events_engagement_id", "engagement_id", "id"),
        Index("ix_activity_events_session_id", "session_id", "id"),
    )


class AuditLog(Base):
    """Security and administrative audit trail."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    target_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    remote_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    diff_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_audit_log_created_at", "created_at"),
        Index("ix_audit_log_action_created", "action", "created_at"),
    )


class TrafficInteraction(Base):
    """HTTP request/response metadata captured by the proxy."""

    __tablename__ = "traffic_interactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=True
    )
    tool_execution_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("tool_executions.id", ondelete="SET NULL"), nullable=True
    )
    proxy_task_tag: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    scheme: Mapped[str] = mapped_column(String(8), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    req_headers: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    res_headers: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    req_body_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    res_body_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    req_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    res_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    duration_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_traffic_engagement_id", "engagement_id", "id"),
        Index("ix_traffic_host_id", "host", "id"),
        Index("ix_traffic_status_code", "status_code"),
        Index("ix_traffic_tool_execution_id", "tool_execution_id"),
    )


class FindingRetest(Base):
    """One retest run against an existing finding."""

    __tablename__ = "finding_retests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    finding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("findings.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    conclusion: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    context_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    constraints_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    llm_profile_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    evidence_ids: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    client_request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_finding_retests_finding_created", "finding_id", "created_at"),
        Index(
            "uq_finding_retests_running_finding",
            "finding_id",
            unique=True,
            sqlite_where=text("status = 'running'"),
        ),
        Index(
            "uq_finding_retests_client_request_id",
            "client_request_id",
            unique=True,
            sqlite_where=text("client_request_id IS NOT NULL"),
        ),
    )


class MCPServer(TimestampMixin, Base):
    """Configured MCP server connection and cached tool catalog."""

    __tablename__ = "mcp_servers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    transport: Mapped[str] = mapped_column(String(16), nullable=False)
    command: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    args: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    env_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    headers_ciphertext: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    env_ciphertext: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    task_scoped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    trust: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unreviewed", server_default=text("'unreviewed'")
    )
    last_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="stopped", server_default=text("'stopped'")
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tools_cache: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class RoleConfig(Base):
    """Per-role system prompt and LLM profile binding."""

    __tablename__ = "role_configs"

    role: Mapped[str] = mapped_column(String(32), primary_key=True)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_is_custom: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    llm_profile_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("llm_profiles.id", ondelete="SET NULL"), nullable=True
    )
    max_steps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    temperature: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    extra: Mapped[dict[str, Any]] = mapped_column(
        "extra", JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class CustomTool(TimestampMixin, Base):
    """Operator-defined argv-based custom tool definition."""

    __tablename__ = "custom_tools"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(
        String(64), nullable=False, default="custom", server_default=text("'custom'")
    )
    executable: Mapped[str] = mapped_column(String(255), nullable=False)
    argv_template: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    timeout_s: Mapped[float] = mapped_column(
        Float, nullable=False, default=120.0, server_default=text("120")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )


class AdminUser(TimestampMixin, Base):
    """Single-admin account (id constrained to 1)."""

    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    __table_args__ = (CheckConstraint("id = 1", name="ck_admin_users_single_row"),)


class AuthSession(Base):
    """Browser session token hash and CSRF metadata (created_at only)."""

    __tablename__ = "auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False
    )
    csrf_secret: Mapped[str] = mapped_column(String(64), nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    remote_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (Index("ix_auth_sessions_expires_at", "expires_at"),)


class AppSetting(Base):
    """Application setting key/value row (updated_at only)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    is_secret: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class LLMCallRecord(Base):
    """Per-API-call LLM recording metadata."""

    __tablename__ = "llm_call_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    llm_profile_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    model: Mapped[str] = mapped_column(String(256), nullable=False)
    correlation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    request_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    response_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True
    )
    tool_calls: Mapped[Optional[list[Any]]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_llm_call_records_engagement_id", "engagement_id"),)


class SteeringAction(Base):
    """Persisted operator steering proposal and decision."""

    __tablename__ = "steering_actions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    engagement_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    action_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    result_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_steering_actions_engagement_id", "engagement_id"),
        Index("ix_steering_actions_session_status", "session_id", "status"),
    )


class TrustedRule(Base):
    """Per-engagement trusted tool or command-prefix approval rule.

    F-05: ``session_id`` scopes a rule to one chat session (empty string means
    an explicit engagement-wide rule); ``expires_at`` is a bounded TTL backstop
    so session rules cannot outlive their usefulness forever.
    """

    __tablename__ = "trusted_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=False
    )
    #: F-05: "" = engagement-wide rule; otherwise the chat session id the rule
    #: was granted in. Non-null with a "" default so the unique index below
    #: deduplicates correctly (SQLite treats NULLs as distinct).
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, default="", server_default="")
    #: F-05: bounded TTL backstop for session-scoped rules (NULL = no expiry).
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    tool_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    rule_type: Mapped[str] = mapped_column(String(24), nullable=False)
    rule_value: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by: Mapped[str] = mapped_column(
        String(64), nullable=False, default="operator", server_default=text("'operator'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_trusted_rules_engagement_id", "engagement_id"),
        Index(
            "uq_trusted_rules_scope_rule",
            "engagement_id",
            "session_id",
            "rule_type",
            "rule_value",
            unique=True,
        ),
    )


class EngagementAsset(Base):
    """Explicitly scoped or imported asset membership for coverage denominator."""

    __tablename__ = "engagement_assets"

    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), primary_key=True
    )
    asset_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("asset_nodes.id", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    in_scope: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_engagement_assets_asset_node_id", "asset_node_id"),)


class RuntimeLease(Base):
    """Transactional semaphore lease for global worker/task slot caps (PRD 13)."""

    __tablename__ = "runtime_leases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    lease_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    holder_id: Mapped[str] = mapped_column(String(128), nullable=False)
    engagement_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_runtime_leases_kind_expires", "lease_kind", "expires_at"),
        Index("ix_runtime_leases_holder", "holder_id"),
    )


class WorkerRuntime(Base):
    """Persisted per-task worker heartbeat/status row for the Workers API view."""

    __tablename__ = "workers_runtime"

    engagement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("engagements.id", ondelete="CASCADE"), primary_key=True
    )
    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    incarnation_id: Mapped[str] = mapped_column(
        String(36), nullable=False, default=lambda: str(uuid.uuid4())
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="idle", server_default=text("'idle'")
    )
    current_intent_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("intents.id", ondelete="SET NULL"), nullable=True
    )
    completed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_workers_runtime_eng_status", "engagement_id", "status"),)
