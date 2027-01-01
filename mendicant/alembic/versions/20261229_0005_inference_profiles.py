"""Add auth_method and reasoning columns and widen protocol on llm_profiles.

Revision ID: 0005_inference_profiles
Revises: 0004_m2_platform
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_inference_profiles"
down_revision = "0004_m2_platform"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("llm_profiles") as batch_op:
        batch_op.alter_column(
            "protocol",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
            existing_server_default=sa.text("'openai'"),
            server_default=sa.text("'openai_chat'"),
        )
        batch_op.add_column(
            sa.Column(
                "auth_method",
                sa.String(length=32),
                nullable=False,
                server_default=sa.text("'none'"),
            )
        )
        batch_op.add_column(
            sa.Column("reasoning_effort", sa.String(length=16), nullable=True)
        )
        batch_op.add_column(
            sa.Column("reasoning_budget_tokens", sa.Integer(), nullable=True)
        )

    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE llm_profiles SET auth_method = CASE "
            "WHEN api_key_env IS NOT NULL AND api_key_env <> '' THEN 'env' "
            "WHEN api_key_ciphertext IS NOT NULL THEN 'api_key' "
            "ELSE 'none' END"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("llm_profiles") as batch_op:
        batch_op.drop_column("reasoning_budget_tokens")
        batch_op.drop_column("reasoning_effort")
        batch_op.drop_column("auth_method")
        batch_op.alter_column(
            "protocol",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
            existing_server_default=sa.text("'openai_chat'"),
            server_default=sa.text("'openai'"),
        )
