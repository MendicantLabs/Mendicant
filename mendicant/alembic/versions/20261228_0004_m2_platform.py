"""M2 platform columns: per-task MITM listener port on engagements.

Revision ID: 0004_m2_platform
Revises: 0003_m1_runtime
Create Date: 2026-12-28

Adds:
- engagements.proxy_port (nullable INTEGER, persisted listener port 18700..18999)
- partial unique index uq_engagements_proxy_port where proxy_port IS NOT NULL
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_m2_platform"
down_revision = "0003_m1_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("engagements", recreate="auto") as batch:
        batch.add_column(sa.Column("proxy_port", sa.Integer(), nullable=True))
    op.create_index(
        "uq_engagements_proxy_port",
        "engagements",
        ["proxy_port"],
        unique=True,
        sqlite_where=sa.text("proxy_port IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_engagements_proxy_port", table_name="engagements")
    with op.batch_alter_table("engagements", recreate="auto") as batch:
        batch.drop_column("proxy_port")
