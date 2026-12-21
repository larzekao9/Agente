"""Autor de mensajes salientes para bandeja humana (G-B1).

Revision ID: 016_human_inbox
Revises: 015_turn_steps
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "016_human_inbox"
down_revision: str | Sequence[str] | None = "015_turn_steps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE outbox_messages ADD COLUMN IF NOT EXISTS "
        "author_role TEXT NOT NULL DEFAULT 'agent'"
    )
    op.execute("ALTER TABLE outbox_messages ADD COLUMN IF NOT EXISTS author_name TEXT")
    op.execute("ALTER TABLE outbox_messages DROP CONSTRAINT IF EXISTS outbox_author_role_check")
    op.execute(
        "ALTER TABLE outbox_messages ADD CONSTRAINT outbox_author_role_check "
        "CHECK (author_role IN ('agent', 'human', 'system'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE outbox_messages DROP CONSTRAINT IF EXISTS outbox_author_role_check")
    op.execute("ALTER TABLE outbox_messages DROP COLUMN IF EXISTS author_name")
    op.execute("ALTER TABLE outbox_messages DROP COLUMN IF EXISTS author_role")
