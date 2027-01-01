"""Set default engagement worker concurrency to 4 and add instructional skill library.

Revision ID: 0006_assessment_skills
Revises: 0005_inference_profiles
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_assessment_skills"
down_revision = "0005_inference_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("engagements") as batch_op:
        batch_op.alter_column(
            "concurrency",
            existing_type=sa.Integer(),
            existing_nullable=False,
            existing_server_default=sa.text("3"),
            server_default=sa.text("4"),
        )

    op.create_table(
        "instructional_skills",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("skill_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("format", sa.String(length=16), nullable=False, server_default=sa.text("'markdown'")),
        sa.Column("origin", sa.String(length=256), nullable=False, server_default=sa.text("'operator'")),
        sa.Column("source_filename", sa.String(length=256), nullable=False, server_default=sa.text("''")),
        sa.Column("version", sa.String(length=64), nullable=False, server_default=sa.text("''")),
        sa.Column("trust", sa.String(length=32), nullable=False, server_default=sa.text("'unreviewed'")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_instructional_skills_trust", "instructional_skills", ["trust"])


def downgrade() -> None:
    op.drop_index("ix_instructional_skills_trust", table_name="instructional_skills")
    op.drop_table("instructional_skills")
    with op.batch_alter_table("engagements") as batch_op:
        batch_op.alter_column(
            "concurrency",
            existing_type=sa.Integer(),
            existing_nullable=False,
            existing_server_default=sa.text("4"),
            server_default=sa.text("3"),
        )
