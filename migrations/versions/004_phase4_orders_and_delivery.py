"""Fase 4: Pedidos, catálogo, tarifas de envío, reservas de stock con TTL e idempotencia.

Revision ID: 004_phase4_orders_and_delivery
Revises: 003_phase3_rag_and_cache
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "004_phase4_orders_and_delivery"
down_revision: str | Sequence[str] | None = "003_phase3_rag_and_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Catálogo de productos (fuente de verdad de precios en centavos y stock)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS products (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            sku TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'USD',
            stock_available INTEGER NOT NULL DEFAULT 0 CHECK (stock_available >= 0),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_products_tenant_sku UNIQUE (tenant_id, sku)
        )
        """
    )

    # 2. Tarifas de envío por zona (nunca calculadas por el modelo)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shipping_zones (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            zone_code TEXT NOT NULL,
            zone_name TEXT NOT NULL,
            fee_cents INTEGER NOT NULL CHECK (fee_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'USD',
            estimated_hours INTEGER NOT NULL DEFAULT 24,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_shipping_zones_tenant_code UNIQUE (tenant_id, zone_code)
        )
        """
    )

    # 3. Pedidos (máquina de estados §7)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_code TEXT NOT NULL,
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            conversation_id BIGINT REFERENCES conversations(id),
            status TEXT NOT NULL DEFAULT 'borrador',
            delivery_type TEXT NOT NULL CHECK (delivery_type IN ('delivery', 'recojo')),
            shipping_zone_code TEXT,
            shipping_address TEXT,
            subtotal_cents INTEGER NOT NULL CHECK (subtotal_cents >= 0),
            shipping_fee_cents INTEGER NOT NULL DEFAULT 0 CHECK (shipping_fee_cents >= 0),
            total_cents INTEGER NOT NULL CHECK (total_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'USD',
            reservation_expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_orders_tenant_code UNIQUE (tenant_id, order_code)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_orders_tenant_customer_status
        ON orders (tenant_id, customer_id, status)
        """
    )

    # 4. Líneas del pedido
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS order_items (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_id BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            product_id BIGINT NOT NULL REFERENCES products(id),
            sku TEXT NOT NULL,
            product_name TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
            line_total_cents INTEGER NOT NULL CHECK (line_total_cents >= 0)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_order_items_order
        ON order_items (tenant_id, order_id)
        """
    )

    # 5. Reservas de stock con vencimiento TTL (H11)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_reservations (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_id BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            product_id BIGINT NOT NULL REFERENCES products(id),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'committed', 'released', 'expired')),
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_stock_reservations_active_exp
        ON stock_reservations (tenant_id, status, expires_at)
        """
    )

    # 6. Historial de transiciones de estado del pedido (auditoría)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS order_status_history (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_id BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            from_status TEXT,
            to_status TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 7. Idempotencia de toda escritura (eventos_accion §9)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS action_events (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            idempotency_key TEXT NOT NULL,
            action_name TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_action_events_tenant_key UNIQUE (tenant_id, idempotency_key)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS action_events")
    op.execute("DROP TABLE IF EXISTS order_status_history")
    op.execute("DROP TABLE IF EXISTS stock_reservations")
    op.execute("DROP TABLE IF EXISTS order_items")
    op.execute("DROP TABLE IF EXISTS orders")
    op.execute("DROP TABLE IF EXISTS shipping_zones")
    op.execute("DROP TABLE IF EXISTS products")
