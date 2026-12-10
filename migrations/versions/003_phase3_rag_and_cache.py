"""Fase 3: Conocimiento RAG (documentos versionados, chunks con HNSW y caché no personal).

Revision ID: 003_phase3_rag_and_cache
Revises: 002_phase1_channel_and_boxes
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "003_phase3_rag_and_cache"
down_revision: str | Sequence[str] | None = "002_phase1_channel_and_boxes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Documentos versionados de catálogo, políticas y FAQ (§10b: tenant_id + language + version)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_documents (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            doc_key TEXT NOT NULL,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            language TEXT NOT NULL DEFAULT 'es',
            content_sha256 TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_knowledge_documents_tenant_key_ver
                UNIQUE (tenant_id, doc_key, version)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_documents_active
        ON knowledge_documents (tenant_id, category, active)
        """
    )

    # 2. Fragmentos (chunks) con embeddings vector(1024) para bge-m3 e índice HNSW
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_chunks (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            document_id BIGINT NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
            doc_key TEXT NOT NULL,
            category TEXT NOT NULL,
            doc_version INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            content TEXT NOT NULL,
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            embedding vector(1024) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_tenant_cat
        ON knowledge_chunks (tenant_id, category, document_id)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_embedding_hnsw
        ON knowledge_chunks
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        """
    )

    # 3. Caché compartida SOLO para contenido no personal (H4, RF-07), por versión de corpus
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS non_personal_cache (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            cache_scope TEXT NOT NULL,
            query_hash TEXT NOT NULL,
            corpus_fingerprint TEXT NOT NULL,
            response_text TEXT NOT NULL,
            sources_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            hit_count INTEGER NOT NULL DEFAULT 0,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_non_personal_scope
                CHECK (cache_scope IN ('politica', 'catalogo', 'faq', 'horario')),
            CONSTRAINT uq_non_personal_cache_key
                UNIQUE (tenant_id, cache_scope, query_hash, corpus_fingerprint)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_non_personal_cache_expires
        ON non_personal_cache (tenant_id, expires_at)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS non_personal_cache")
    op.execute("DROP TABLE IF EXISTS knowledge_chunks")
    op.execute("DROP TABLE IF EXISTS knowledge_documents")
