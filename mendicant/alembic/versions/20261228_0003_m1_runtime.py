"""M1 runtime columns and lease/worker runtime tables.

Revision ID: 0003_m1_runtime
Revises: 0002_platform_core
Create Date: 2026-12-28

Adds:
- engagements.policy_revision (default 1) and engagements.policy_stopped (default 0)
- intents.state_version (default 0), intents.metadata JSON, intents.plan_step_key
- auth_sessions.revoked_at (nullable, idle/sliding session revocation support)
- worker_steps.worker_id (nullable) plus reverse engagement+worker index
- runtime_leases (transactional TTL semaphore slots)
- workers_runtime (per-task worker status heartbeats)
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_m1_runtime"
down_revision = "0002_platform_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("engagements", recreate="auto") as batch:
        batch.add_column(
            sa.Column(
                "policy_revision",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            )
        )
        batch.add_column(
            sa.Column(
                "policy_stopped",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )

    with op.batch_alter_table("intents", recreate="auto") as batch:
        batch.add_column(
            sa.Column(
                "state_version",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch.add_column(
            sa.Column(
                "metadata",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
        )
        batch.add_column(sa.Column("plan_step_key", sa.String(length=64), nullable=True))

    with op.batch_alter_table("auth_sessions", recreate="auto") as batch:
        batch.add_column(sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))

    with op.batch_alter_table("worker_steps", recreate="auto") as batch:
        batch.add_column(sa.Column("worker_id", sa.String(length=128), nullable=True))
    op.create_index(
        "ix_worker_steps_engagement_worker",
        "worker_steps",
        ["engagement_id", "worker_id"],
    )

    op.create_table(
        "runtime_leases",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("lease_kind", sa.String(length=24), nullable=False),
        sa.Column("holder_id", sa.String(length=128), nullable=False),
        sa.Column(
            "engagement_id",
            sa.String(length=36),
            sa.ForeignKey("engagements.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_runtime_leases_kind_expires", "runtime_leases", ["lease_kind", "expires_at"]
    )
    op.create_index("ix_runtime_leases_holder", "runtime_leases", ["holder_id"])

    op.create_table(
        "workers_runtime",
        sa.Column(
            "engagement_id",
            sa.String(length=36),
            sa.ForeignKey("engagements.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("worker_id", sa.String(length=128), primary_key=True),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'idle'"),
        ),
        sa.Column(
            "current_intent_id",
            sa.String(length=36),
            sa.ForeignKey("intents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "completed_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_workers_runtime_eng_status", "workers_runtime", ["engagement_id", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_workers_runtime_eng_status", table_name="workers_runtime")
    op.drop_table("workers_runtime")
    op.drop_index("ix_runtime_leases_holder", table_name="runtime_leases")
    op.drop_index("ix_runtime_leases_kind_expires", table_name="runtime_leases")
    op.drop_table("runtime_leases")

    op.drop_index("ix_worker_steps_engagement_worker", table_name="worker_steps")
    with op.batch_alter_table("worker_steps", recreate="auto") as batch:
        batch.drop_column("worker_id")

    with op.batch_alter_table("auth_sessions", recreate="auto") as batch:
        batch.drop_column("revoked_at")

    with op.batch_alter_table("intents", recreate="auto") as batch:
        batch.drop_column("plan_step_key")
        batch.drop_column("metadata")
        batch.drop_column("state_version")

    with op.batch_alter_table("engagements", recreate="auto") as batch:
        batch.drop_column("policy_stopped")
        batch.drop_column("policy_revision")
