"""Memoria de la conversación: temas, decisiones, preguntas pendientes y eventos.

Revision ID: 012_conversation_memory
Revises: 011_vector_memory_and_arm_cache
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "012_conversation_memory"
down_revision: str | Sequence[str] | None = "011_vector_memory_and_arm_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_topics (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            customer_id BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            kind TEXT NOT NULL DEFAULT 'compra',
            status TEXT NOT NULL DEFAULT 'activo'
                CHECK (status IN ('activo', 'en_pausa', 'completado', 'cancelado')),
            waiting TEXT NOT NULL DEFAULT 'nada'
                CHECK (waiting IN ('nada', 'cliente', 'negocio')),
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            version INTEGER NOT NULL DEFAULT 1,
            opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_conversation_topics_active "
        "ON conversation_topics (tenant_id, conversation_id) WHERE status = 'activo'"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS topic_decisions (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            topic_id BIGINT NOT NULL REFERENCES conversation_topics(id) ON DELETE CASCADE,
            field TEXT NOT NULL,
            item_id TEXT NOT NULL DEFAULT '',
            old_value JSONB,
            new_value JSONB,
            status TEXT NOT NULL DEFAULT 'vigente'
                CHECK (status IN ('vigente', 'reemplazada', 'anulada')),
            source_inbox_id BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_topic_decisions_topic "
        "ON topic_decisions (tenant_id, topic_id, field, item_id)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_questions (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            topic_id BIGINT NOT NULL REFERENCES conversation_topics(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            options JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'abierta'
                CHECK (status IN ('abierta', 'respondida', 'vencida', 'reemplazada')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            closed_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_questions_open "
        "ON pending_questions (tenant_id, topic_id) WHERE status = 'abierta'"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_events (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            topic_id BIGINT REFERENCES conversation_topics(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_events_conversation "
        "ON conversation_events (tenant_id, conversation_id, id)"
    )


def downgrade() -> None:
    for table in (
        "conversation_events",
        "pending_questions",
        "topic_decisions",
        "conversation_topics",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table}")
