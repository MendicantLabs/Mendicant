"""Persist source execution outcomes and artifact retrieval provenance.

Revision ID: 0010_execution_readiness
Revises: 0009_participant_routing
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_execution_readiness"
down_revision = "0009_participant_routing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tool_executions") as batch_op:
        batch_op.add_column(sa.Column("exit_code", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("timed_out", sa.Boolean(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(
            sa.Column("diagnostics_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'"))
        )
        batch_op.add_column(sa.Column("retrieval_status", sa.String(length=16), nullable=True))
        batch_op.add_column(
            sa.Column(
                "source_tool_execution_id",
                sa.String(length=36),
                sa.ForeignKey(
                    "tool_executions.id",
                    ondelete="SET NULL",
                    name="fk_tool_executions_source_tool_execution_id",
                ),
                nullable=True,
            )
        )
        batch_op.create_index(
            "ix_tool_executions_source_tool_execution_id",
            ["source_tool_execution_id"],
        )
    op.execute("UPDATE tool_executions SET timed_out = 1 WHERE exit_status = 'timeout'")


def downgrade() -> None:
    with op.batch_alter_table("tool_executions") as batch_op:
        batch_op.drop_index("ix_tool_executions_source_tool_execution_id")
        batch_op.drop_column("source_tool_execution_id")
        batch_op.drop_column("retrieval_status")
        batch_op.drop_column("diagnostics_json")
        batch_op.drop_column("timed_out")
        batch_op.drop_column("exit_code")
