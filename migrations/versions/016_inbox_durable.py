"""Inbox durable: intentos, próximo intento, lease y fallos; envíos en curso y dudosos.

Revision ID: 016_inbox_durable
Revises: 015_turn_steps
Create Date: 2026-12-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "016_inbox_durable"
down_revision: str | Sequence[str] | None = "015_turn_steps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE inbox_messages
            ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS last_error_code TEXT,
            ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS failed_at TIMESTAMPTZ
        """
    )
    op.execute(
        """
        ALTER TABLE inbox_messages
            ADD CONSTRAINT inbox_status_valido
            CHECK (status IN ('pending', 'processing', 'processed', 'failed'))
        """
    )
    # El worker busca lo listo para atender: pendientes y leases que pudieron vencer.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_inbox_worker
        ON inbox_messages (next_attempt_at, received_at)
        WHERE status IN ('pending', 'processing')
        """
    )
    op.execute(
        "ALTER TABLE outbox_messages ADD COLUMN IF NOT EXISTS sending_started_at TIMESTAMPTZ"
    )
    op.execute(
        """
        ALTER TABLE outbox_messages
            ADD CONSTRAINT outbox_status_valido
            CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown'))
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE outbox_messages DROP CONSTRAINT IF EXISTS outbox_status_valido")
    op.execute(
        "UPDATE outbox_messages SET status = 'failed' WHERE status IN ('sending', 'unknown')"
    )
    op.execute("ALTER TABLE outbox_messages DROP COLUMN IF EXISTS sending_started_at")
    op.execute("DROP INDEX IF EXISTS ix_inbox_worker")
    op.execute("ALTER TABLE inbox_messages DROP CONSTRAINT IF EXISTS inbox_status_valido")
    op.execute("UPDATE inbox_messages SET status = 'pending' WHERE status = 'processing'")
    op.execute("UPDATE inbox_messages SET status = 'processed' WHERE status = 'failed'")
    for column in (
        "failed_at",
        "lease_expires_at",
        "last_error_code",
        "next_attempt_at",
        "attempts",
    ):
        op.execute(f"ALTER TABLE inbox_messages DROP COLUMN IF EXISTS {column}")
