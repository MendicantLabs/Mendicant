"""Scope session trusted rules to a single chat session with a TTL backstop.

Revision ID: 0011_session_trusted_rules
Revises: 0010_execution_readiness
Create Date: 2027-01-01

F-05: ``session_tool`` / ``session_command_prefix`` trusted rules were
engagement-wide and non-expiring. Add ``session_id`` ("" = engagement-wide,
otherwise the chat session the rule was granted in) and ``expires_at``
(bounded TTL backstop, NULL = no expiry) to ``trusted_rules``.

The old unique index ``uq_trusted_rules_scope_rule`` on
``(engagement_id, rule_type, rule_value)`` is replaced with one on
``(engagement_id, session_id, rule_type, rule_value)``. ``session_id`` is
NOT NULL with a server default of "" so SQLite (which treats NULLs as
distinct in unique indexes) still deduplicates engagement-wide rows and
``on_conflict_do_nothing`` keeps working. Existing rows are backfilled to
``session_id = ""`` by the server default during the batch recreate; they
stay engagement-scoped legacy rules (documented choice).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_session_trusted_rules"
down_revision = "0010_execution_readiness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("trusted_rules") as batch_op:
        batch_op.add_column(
            sa.Column("session_id", sa.String(length=36), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.drop_index("uq_trusted_rules_scope_rule")
        batch_op.create_index(
            "uq_trusted_rules_scope_rule",
            ["engagement_id", "session_id", "rule_type", "rule_value"],
            unique=True,
        )
    # Explicit backfill for non-SQLite dialects where server_default does not
    # rewrite existing rows during ALTER TABLE.
    op.execute(sa.text("UPDATE trusted_rules SET session_id = '' WHERE session_id IS NULL"))


def downgrade() -> None:
    with op.batch_alter_table("trusted_rules") as batch_op:
        batch_op.drop_index("uq_trusted_rules_scope_rule")
        batch_op.create_index(
            "uq_trusted_rules_scope_rule",
            ["engagement_id", "rule_type", "rule_value"],
            unique=True,
        )
        batch_op.drop_column("expires_at")
        batch_op.drop_column("session_id")