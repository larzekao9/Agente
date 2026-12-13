"""Simulador Fase 1: tabla sim_messages para historial y estado del chat tipo WhatsApp.

Revision ID: 008_sim_messages
Revises: 007_phase8_long_term_memory
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "008_sim_messages"
down_revision: str | Sequence[str] | None = "007_phase8_long_term_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS sim_messages (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            chat_id TEXT NOT NULL,
            customer_phone TEXT,
            customer_bsuid TEXT,
            customer_name TEXT NOT NULL DEFAULT 'Cliente Simulado',
            direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
            sender_role TEXT NOT NULL DEFAULT 'customer'
                CHECK (sender_role IN ('customer', 'nova', 'human_agent')),
            message_type TEXT NOT NULL DEFAULT 'text',
            external_message_id TEXT NOT NULL,
            idempotency_key TEXT,
            text_body TEXT,
            payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            delivery_status TEXT NOT NULL DEFAULT 'sent'
                CHECK (
                    delivery_status IN ('sending', 'sent', 'delivered', 'read', 'failed', 'deleted')
                ),
            trace_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sim_messages_chat_order
        ON sim_messages (tenant_id, chat_id, created_at ASC, id ASC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS sim_messages")
