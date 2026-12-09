"""Fase 0: pgvector, tabla de inquilinos (tenant_id desde día 0) y tabla base de embeddings.

Revision ID: 001_initial_foundation
Revises:
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "001_initial_foundation"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS tenants (
            tenant_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    op.execute(
        """
        INSERT INTO tenants (tenant_id, name)
        VALUES ('default', 'Default Tenant')
        ON CONFLICT (tenant_id) DO NOTHING
        """
    )

    # Tabla base de prueba y verificación de embeddings (Fase 0).
    # En Fase 3 se agregarán tablas completas de documentos/fragmentos con índice HNSW.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS embedding_samples (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            content TEXT NOT NULL,
            model_name TEXT NOT NULL,
            embedding vector(1024) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_embedding_samples_tenant
        ON embedding_samples (tenant_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS embedding_samples")
    op.execute("DROP TABLE IF EXISTS tenants")
