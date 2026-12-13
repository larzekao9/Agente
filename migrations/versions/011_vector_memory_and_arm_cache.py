"""Fragmentos vectoriales de cada conversación y caché de consultas al ARM.

Revision ID: 011_vector_memory_and_arm_cache
Revises: 010_arm_event_deliveries
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "011_vector_memory_and_arm_cache"
down_revision: str | Sequence[str] | None = "010_arm_event_deliveries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_vectors (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            customer_id BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            source_id BIGINT NOT NULL,
            chunk_index INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            embedding vector(1024) NOT NULL,
            said_at TIMESTAMPTZ NOT NULL,
            UNIQUE (tenant_id, source, source_id, chunk_index)
        )
        """
    )
    # Se busca siempre dentro de un cliente: son pocas filas y basta este índice.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_vectors_customer "
        "ON conversation_vectors (tenant_id, customer_id, said_at)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS arm_cache (
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            operation TEXT NOT NULL,
            cache_key TEXT NOT NULL,
            question TEXT NOT NULL,
            payload JSONB NOT NULL,
            embedding vector(1024),
            hits INTEGER NOT NULL DEFAULT 0,
            stored_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, operation, cache_key)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS arm_cache")
    op.execute("DROP TABLE IF EXISTS conversation_vectors")
