"""Detalle de tiempos y fallos de cada turno.

Revision ID: 015_turn_steps
Revises: 014_delivery_tracking
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "015_turn_steps"
down_revision: str | Sequence[str] | None = "014_delivery_tracking"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE turn_traces ADD COLUMN IF NOT EXISTS steps_json JSONB "
        "NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE turn_traces DROP COLUMN IF EXISTS steps_json")
