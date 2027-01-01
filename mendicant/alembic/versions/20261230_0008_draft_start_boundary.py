"""Keep draft creation timestamps separate from execution start.

Revision ID: 0008_draft_start_boundary
Revises: 0007_oversight_workspace
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_draft_start_boundary"
down_revision = "0007_oversight_workspace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("engagements") as batch_op:
        batch_op.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=False,
            existing_server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=True,
            server_default=None,
        )
    op.execute("UPDATE engagements SET started_at = NULL WHERE status = 'draft'")


def downgrade() -> None:
    op.execute("UPDATE engagements SET started_at = created_at WHERE started_at IS NULL")
    with op.batch_alter_table("engagements") as batch_op:
        batch_op.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=True,
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        )
