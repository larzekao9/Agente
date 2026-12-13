"""Resumen por tema y fecha de olvido de cada conversación.

Revision ID: 013_long_term_memory
Revises: 012_conversation_memory
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "013_long_term_memory"
down_revision: str | Sequence[str] | None = "012_conversation_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Sin clave foránea: el resumen sobrevive a su tema hasta que venza.
    op.execute("ALTER TABLE conversation_summaries ADD COLUMN IF NOT EXISTS topic_id BIGINT")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_conversation_summaries_topic "
        "ON conversation_summaries (tenant_id, topic_id) WHERE topic_id IS NOT NULL"
    )
    # Lo anterior a esta fecha ya no lo lee el agente (el cliente pidió borrarlo).
    op.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS forgotten_before TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_conversation_summaries_topic")
    op.execute("ALTER TABLE conversation_summaries DROP COLUMN IF EXISTS topic_id")
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS forgotten_before")
