"""Fase 8: Memoria larga (perfil, recuerdos con procedencia/expiración y resúmenes).

Revision ID: 007_phase8_long_term_memory
Revises: 006_phase7_observability_and_ops
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "007_phase8_long_term_memory"
down_revision: str | Sequence[str] | None = "006_phase7_observability_and_ops"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Perfil persistente del cliente (preferencias de idioma y entrega)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_profiles (
            customer_id BIGINT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            preferred_language TEXT NOT NULL DEFAULT 'es',
            preferred_delivery_type TEXT CHECK (
                preferred_delivery_type IS NULL
                OR preferred_delivery_type IN ('delivery', 'recojo')
            ),
            default_zone_code TEXT,
            default_shipping_address TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 2. Recuerdos con procedencia y expiración (§9, Fase 8)
    # Restricción CHECK innegociable: nada dicho por el cliente puede alterar precios/descuentos.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_memories (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            customer_id BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            memory_key TEXT NOT NULL,
            memory_value TEXT NOT NULL,
            category TEXT NOT NULL
                CHECK (category IN ('preference', 'address', 'context', 'commercial_claim')),
            provenance TEXT NOT NULL
                CHECK (provenance IN ('customer_stated', 'system_verified', 'human_verified')),
            trusted_for_pricing BOOLEAN NOT NULL DEFAULT FALSE,
            expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_customer_stated_never_pricing
                CHECK (NOT (provenance = 'customer_stated' AND trusted_for_pricing = TRUE)),
            CONSTRAINT uq_customer_memories_tenant_cust_key
                UNIQUE (tenant_id, customer_id, memory_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_customer_memories_active
        ON customer_memories (tenant_id, customer_id, expires_at)
        """
    )

    # 3. Resúmenes de conversaciones previas (enmascarados para contexto entre sesiones)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_summaries (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            customer_id BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
            summary_text TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_conversation_summaries_cust
        ON conversation_summaries (tenant_id, customer_id, created_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS conversation_summaries")
    op.execute("DROP TABLE IF EXISTS customer_memories")
    op.execute("DROP TABLE IF EXISTS customer_profiles")
