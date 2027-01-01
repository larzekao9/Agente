"""Ajustes y canales por negocio, pausa por respuesta del dueño y pausa general.

Revision ID: 017_plataforma
Revises: 016_human_inbox
Create Date: 2026-12-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "017_plataforma"
down_revision: str | Sequence[str] | None = "016_human_inbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE negocio_ajustes (
            tenant_id TEXT PRIMARY KEY REFERENCES tenants(tenant_id),
            version BIGINT NOT NULL,
            ajustes_json JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE canales_negocio (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            tipo TEXT NOT NULL DEFAULT 'whatsapp' CHECK (tipo IN ('whatsapp')),
            proveedor TEXT NOT NULL DEFAULT 'kapso' CHECK (proveedor IN ('kapso')),
            external_id TEXT,
            numero_visible TEXT,
            estado TEXT NOT NULL DEFAULT 'conectando'
                CHECK (estado IN ('conectando', 'conectado', 'con_falla', 'desconectado')),
            customer_id TEXT,
            enlace_url TEXT,
            enlace_expira_en TIMESTAMPTZ,
            webhook_id TEXT,
            ultimo_error TEXT,
            conectado_en TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, tipo),
            CHECK (estado <> 'conectado' OR external_id IS NOT NULL)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_canales_numero ON canales_negocio (proveedor, external_id) "
        "WHERE external_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_canales_customer ON canales_negocio (proveedor, customer_id) "
        "WHERE customer_id IS NOT NULL"
    )
    op.execute(
        """
        CREATE TABLE pausas_dueno (
            conversation_id BIGINT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            hasta TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE plataforma_control (
            id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            pausada BOOLEAN NOT NULL DEFAULT false,
            motivo TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT 'system',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("INSERT INTO plataforma_control (id) VALUES (1)")
    # El identificador con que el ARM conoce al cliente no cambia aunque después llegue su teléfono.
    op.execute(
        """
        CREATE TABLE identidad_arm (
            customer_id BIGINT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            resource_id TEXT NOT NULL,
            UNIQUE (tenant_id, resource_id)
        )
        """
    )
    op.execute(
        """
        INSERT INTO identidad_arm (customer_id, tenant_id, resource_id)
        SELECT id, tenant_id, CASE
            WHEN regexp_replace(COALESCE(phone_number, ''), '\\D', '', 'g') <> ''
            THEN 'wa:+' || regexp_replace(phone_number, '\\D', '', 'g')
            ELSE 'bsuid:' || business_scoped_user_id END
        FROM customers
        WHERE regexp_replace(COALESCE(phone_number, ''), '\\D', '', 'g') <> ''
           OR business_scoped_user_id IS NOT NULL
        ORDER BY id
        ON CONFLICT DO NOTHING
        """
    )
    op.execute("CREATE INDEX idx_turn_traces_consumo ON turn_traces (tenant_id, created_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_turn_traces_consumo")
    for tabla in (
        "identidad_arm",
        "plataforma_control",
        "pausas_dueno",
        "canales_negocio",
        "negocio_ajustes",
    ):
        op.execute(f"DROP TABLE IF EXISTS {tabla}")
