"""Reintentos de envío y seguimiento de entrega.

Revision ID: 014_delivery_tracking
Revises: 013_long_term_memory
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "014_delivery_tracking"
down_revision: str | Sequence[str] | None = "013_long_term_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for column in ("next_attempt_at", "delivered_at", "read_at"):
        op.execute(f"ALTER TABLE outbox_messages ADD COLUMN IF NOT EXISTS {column} TIMESTAMPTZ")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_outbox_external "
        "ON outbox_messages (tenant_id, external_message_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_outbox_external")
    for column in ("next_attempt_at", "delivered_at", "read_at"):
        op.execute(f"ALTER TABLE outbox_messages DROP COLUMN IF EXISTS {column}")
