"""Fase 1: Canal y bandeja (clientes, conversaciones, idempotencia, inbox, outbox, medios).

Revision ID: 002_phase1_channel_and_boxes
Revises: 001_initial_foundation
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "002_phase1_channel_and_boxes"
down_revision: str | Sequence[str] | None = "001_initial_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Clientes con identidad por business_scoped_user_id y/o phone_number (H8)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS customers (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            business_scoped_user_id TEXT,
            phone_number TEXT,
            display_name TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_customer_identity
                CHECK (business_scoped_user_id IS NOT NULL OR phone_number IS NOT NULL)
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_customers_tenant_bsuid
        ON customers (tenant_id, business_scoped_user_id)
        WHERE business_scoped_user_id IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_customers_tenant_phone
        ON customers (tenant_id, phone_number)
        WHERE phone_number IS NOT NULL
        """
    )

    # 2. Conversaciones con tracking de last_inbound_at (ventana de 24 h)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS conversations (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            channel TEXT NOT NULL DEFAULT 'whatsapp',
            external_conversation_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            last_inbound_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_conversations_tenant_channel_ext
                UNIQUE (tenant_id, channel, external_conversation_id)
        )
        """
    )

    # 3. Claves de idempotencia de webhooks (Kapso X-Idempotency-Key)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS webhook_idempotency (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            idempotency_key TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT 'whatsapp',
            received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_webhook_idempotency_tenant_key
                UNIQUE (tenant_id, idempotency_key)
        )
        """
    )

    # 4. Bandeja de entrada (persistir primero, procesar después)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS inbox_messages (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            conversation_id BIGINT NOT NULL REFERENCES conversations(id),
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            channel TEXT NOT NULL DEFAULT 'whatsapp',
            external_message_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            message_type TEXT NOT NULL,
            text_body TEXT,
            button_reply_id TEXT,
            attachments_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            raw_payload JSONB NOT NULL,
            sequence_number INTEGER,
            received_at TIMESTAMPTZ NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            batch_id TEXT,
            processed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_inbox_pending_order
        ON inbox_messages (tenant_id, conversation_id, status, received_at, sequence_number)
        """
    )

    # 5. Bandeja de salida (texto, botones, plantilla + fallback 131047)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS outbox_messages (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            conversation_id BIGINT NOT NULL REFERENCES conversations(id),
            channel TEXT NOT NULL DEFAULT 'whatsapp',
            idempotency_key TEXT NOT NULL,
            delivery_mode TEXT NOT NULL,
            payload_json JSONB NOT NULL,
            fallback_template_name TEXT,
            fallback_template_params JSONB,
            status TEXT NOT NULL DEFAULT 'pending',
            external_message_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at TIMESTAMPTZ,
            CONSTRAINT uq_outbox_tenant_idempotency
                UNIQUE (tenant_id, idempotency_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_outbox_pending
        ON outbox_messages (tenant_id, status, created_at)
        """
    )

    # 6. Archivos de medios descargados a almacenamiento privado (D5)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS media_files (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            inbox_message_id BIGINT REFERENCES inbox_messages(id),
            storage_backend TEXT NOT NULL,
            storage_key TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            size_bytes BIGINT NOT NULL,
            sha256_hex TEXT NOT NULL,
            original_filename TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_media_files_tenant_msg
        ON media_files (tenant_id, inbox_message_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS media_files")
    op.execute("DROP TABLE IF EXISTS outbox_messages")
    op.execute("DROP TABLE IF EXISTS inbox_messages")
    op.execute("DROP TABLE IF EXISTS webhook_idempotency")
    op.execute("DROP TABLE IF EXISTS conversations")
    op.execute("DROP TABLE IF EXISTS customers")
