"""Fase 2 integración ARM: retira tablas locales de productos, pedidos, pagos y zonas.

El ARM pasa a ser el único dueño de catálogo, stock, pedidos, pagos, entregas y ventas.
El agente conserva: tenants, canal (inbox/outbox/conversations/customers), RAG,
memoria larga, guardrails/handoff, observabilidad, panel_users (ops) y simulador.

Revision ID: 009_retire_local_commerce
Revises: 008_sim_messages
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "009_retire_local_commerce"
down_revision: str | Sequence[str] | None = "008_sim_messages"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS refund_requests CASCADE;
        DROP TABLE IF EXISTS payment_receipts CASCADE;
        DROP TABLE IF EXISTS stock_reservations CASCADE;
        DROP TABLE IF EXISTS order_items CASCADE;
        DROP TABLE IF EXISTS orders CASCADE;
        DROP TABLE IF EXISTS shipping_zones CASCADE;
        DROP TABLE IF EXISTS products CASCADE;
        """
    )


def downgrade() -> None:
    # Las tablas de comercio ya no pertenecen al agente; para restaurarlas usar migraciones 004-005.
    pass
