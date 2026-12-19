"""Handoff con relojes propios: solicitud, toma y reanudación (Agente #10).

`updated_at` deja de ser el reloj del plazo: lo actualiza cada mensaje entrante.

Revision ID: 017_handoff_clock
Revises: 016_inbox_durable
Create Date: 2026-12-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "017_handoff_clock"
down_revision: str | Sequence[str] | None = "016_inbox_durable"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("handoff_requested_at", "TIMESTAMPTZ"),
    ("handoff_taken_at", "TIMESTAMPTZ"),
    ("handoff_taken_by", "TEXT"),
    ("handoff_resumed_at", "TIMESTAMPTZ"),
    ("handoff_resumed_by", "TEXT"),
    ("handoff_reason", "TEXT"),
    ("handoff_delivery", "TEXT"),
)


def upgrade() -> None:
    for name, kind in _COLUMNS:
        op.execute(f"ALTER TABLE conversations ADD COLUMN IF NOT EXISTS {name} {kind}")
    op.execute(
        """
        ALTER TABLE conversations
            ADD CONSTRAINT conversations_handoff_delivery_valida
            CHECK (handoff_delivery IS NULL
                   OR handoff_delivery IN ('pending', 'delivered', 'failed', 'not_configured'))
        """
    )
    # Los handoff en curso conservan su inicio aproximado: no se reinicia ningún plazo.
    op.execute(
        """
        UPDATE conversations c
        SET handoff_requested_at = c.updated_at,
            handoff_taken_at = (
                SELECT max(a.created_at) FROM audit_logs a
                WHERE a.tenant_id = c.tenant_id AND a.action = 'handoff_taken'
                  AND a.resource_type = 'conversation' AND a.resource_id = c.id::text
                  AND a.created_at >= c.updated_at
            )
        WHERE c.status = 'handoff' AND c.handoff_requested_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE conversations DROP CONSTRAINT IF EXISTS conversations_handoff_delivery_valida"
    )
    for name, _ in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE conversations DROP COLUMN IF EXISTS {name}")
