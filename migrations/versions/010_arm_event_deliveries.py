"""Fase 3 integración ARM: entregas de eventos del ARM ya recibidas (deduplicación).

El ARM entrega los eventos al menos una vez: el mismo `X-Arm-Delivery-Id` puede llegar varias
veces. La clave primaria (tenant, delivery) hace que el segundo intento no repita el mensaje.

Revision ID: 010_arm_event_deliveries
Revises: 009_retire_local_commerce
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "010_arm_event_deliveries"
down_revision: str | Sequence[str] | None = "009_retire_local_commerce"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS arm_event_deliveries (
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            delivery_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            order_code TEXT,
            outcome TEXT NOT NULL,
            received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (tenant_id, delivery_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS arm_event_deliveries")
