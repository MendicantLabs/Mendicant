"""Add durable tool-free oversight conversations.

Revision ID: 0007_oversight_workspace
Revises: 0006_assessment_skills
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_oversight_workspace"
down_revision = "0006_assessment_skills"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oversight_conversations",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "engagement_id",
            sa.String(length=36),
            sa.ForeignKey("engagements.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "engagement_id",
            "role",
            "subject_id",
            name="uq_oversight_conversation_participant",
        ),
    )
    op.create_index(
        "ix_oversight_conversations_engagement_updated",
        "oversight_conversations",
        ["engagement_id", "updated_at"],
    )
    op.create_table(
        "oversight_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "conversation_id",
            sa.String(length=36),
            sa.ForeignKey("oversight_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("delivery_status", sa.String(length=16), nullable=False),
        sa.Column("status_detail", sa.String(length=64), nullable=True),
        sa.Column("provenance", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_oversight_messages_conversation_id",
        "oversight_messages",
        ["conversation_id", "created_at", "id"],
    )
    op.create_index(
        "ix_oversight_messages_delivery_status",
        "oversight_messages",
        ["delivery_status", "role"],
    )


def downgrade() -> None:
    op.drop_index("ix_oversight_messages_delivery_status", table_name="oversight_messages")
    op.drop_index("ix_oversight_messages_conversation_id", table_name="oversight_messages")
    op.drop_table("oversight_messages")
    op.drop_index(
        "ix_oversight_conversations_engagement_updated",
        table_name="oversight_conversations",
    )
    op.drop_table("oversight_conversations")
