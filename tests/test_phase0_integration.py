"""Pruebas de integración de la Fase 0 (requieren PostgreSQL+pgvector y Ollama local)."""

import pytest
from pgvector import Vector

from nova.config import get_settings
from nova.infra.db import check_pgvector, get_db_connection
from nova.infra.models_gateway import get_model_gateway


@pytest.mark.integration
async def test_pgvector_extension_works() -> None:
    """Criterio Fase 0: SELECT '[1,2,3]'::vector funciona."""
    vec = await check_pgvector(get_settings())
    assert vec == "[1,2,3]"


@pytest.mark.integration
async def test_ollama_embedding_and_pgvector_roundtrip() -> None:
    """Criterio Fase 0: un embedding de prueba generado y guardado en PostgreSQL."""
    settings = get_settings()
    gateway = get_model_gateway(settings)
    embedding = await gateway.embed("Prueba de embedding para Nova Fase 0")
    assert len(embedding) == settings.ollama_embedding_dim

    async with get_db_connection(settings) as conn, conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO embedding_samples (tenant_id, content, model_name, embedding)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (
                settings.nova_default_tenant_id,
                "Prueba de embedding para Nova Fase 0",
                settings.ollama_embedding_model,
                Vector(embedding),
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        sample_id = row["id"]

        await cur.execute(
            "DELETE FROM embedding_samples WHERE id = %s",
            (sample_id,),
        )
        await conn.commit()
