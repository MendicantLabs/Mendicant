"""Add participant identities and incarnation-bound worker directives.

Revision ID: 0009_participant_routing
Revises: 0008_draft_start_boundary
Create Date: 2026-12-30
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0009_participant_routing"
down_revision = "0008_draft_start_boundary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("workers_runtime") as batch_op:
        batch_op.add_column(sa.Column("incarnation_id", sa.String(length=36), nullable=True))
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT engagement_id, worker_id FROM workers_runtime")).all()
    for engagement_id, worker_id in rows:
        bind.execute(
            sa.text(
                "UPDATE workers_runtime SET incarnation_id = :incarnation_id "
                "WHERE engagement_id = :engagement_id AND worker_id = :worker_id"
            ),
            {
                "incarnation_id": str(uuid.uuid4()),
                "engagement_id": engagement_id,
                "worker_id": worker_id,
            },
        )
    with op.batch_alter_table("workers_runtime") as batch_op:
        batch_op.alter_column(
            "incarnation_id", existing_type=sa.String(length=36), nullable=False
        )

    with op.batch_alter_table("chat_sessions") as batch_op:
        batch_op.add_column(sa.Column("participant_role", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("participant_subject_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("participant_incarnation_id", sa.String(length=36), nullable=True))
        batch_op.create_index(
            "ix_chat_sessions_participant",
            ["engagement_id", "participant_role", "participant_subject_id"],
        )
    op.execute(
        """
        UPDATE chat_sessions
        SET participant_role = 'retester',
            participant_subject_id = (
                SELECT finding_retests.id FROM finding_retests
                WHERE finding_retests.session_id = chat_sessions.id
            ),
            participant_incarnation_id = (
                SELECT finding_retests.id FROM finding_retests
                WHERE finding_retests.session_id = chat_sessions.id
            )
        WHERE kind = 'retest'
          AND EXISTS (
              SELECT 1 FROM finding_retests
              WHERE finding_retests.session_id = chat_sessions.id
          )
        """
    )

    op.create_table(
        "worker_directives",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "engagement_id",
            sa.String(length=36),
            sa.ForeignKey("engagements.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("worker_id", sa.String(length=128), nullable=False),
        sa.Column(
            "conversation_id",
            sa.String(length=36),
            sa.ForeignKey("oversight_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "operator_message_id",
            sa.Integer(),
            sa.ForeignKey("oversight_messages.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False, server_default=sa.text("'recorded'")),
        sa.Column("target_incarnation_id", sa.String(length=36), nullable=True),
        sa.Column("consumed_incarnation_id", sa.String(length=36), nullable=True),
        sa.Column("status_detail", sa.String(length=64), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_worker_directives_worker_state",
        "worker_directives",
        ["engagement_id", "worker_id", "state", "created_at", "id"],
    )
    op.create_index(
        "ix_worker_directives_target_state",
        "worker_directives",
        ["target_incarnation_id", "state"],
    )
    op.create_index(
        "ix_worker_directives_conversation",
        "worker_directives",
        ["conversation_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_worker_directives_conversation", table_name="worker_directives")
    op.drop_index("ix_worker_directives_target_state", table_name="worker_directives")
    op.drop_index("ix_worker_directives_worker_state", table_name="worker_directives")
    op.drop_table("worker_directives")
    with op.batch_alter_table("chat_sessions") as batch_op:
        batch_op.drop_index("ix_chat_sessions_participant")
        batch_op.drop_column("participant_incarnation_id")
        batch_op.drop_column("participant_subject_id")
        batch_op.drop_column("participant_role")
    with op.batch_alter_table("workers_runtime") as batch_op:
        batch_op.drop_column("incarnation_id")
