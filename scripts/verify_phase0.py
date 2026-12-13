"""Verificación de criterios de aceptación de la Fase 0 (Fundamentos).

Comprueba:
1. SELECT '[1,2,3]'::vector funciona en PostgreSQL.
2. Ollama genera un embedding real con el modelo configurado.
3. El embedding se guarda y se consulta en PostgreSQL (pgvector) con tenant_id.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pgvector import Vector

from nova.config import get_settings
from nova.infra.db import check_pgvector, get_db_connection
from nova.infra.models_gateway import get_model_gateway


async def main() -> int:
    settings = get_settings()

    print("1. Verificando pgvector en PostgreSQL...")
    vec_str = await check_pgvector(settings)
    print(f"   OK -> SELECT '[1,2,3]'::vector = {vec_str}")

    print(f"2. Generando embedding de prueba con Ollama ({settings.ollama_embedding_model})...")
    gateway = get_model_gateway(settings)
    sample_text = "Política de reembolso de Nova: límite de 50 dólares con aprobación humana."
    embedding = await gateway.embed(sample_text)
    print(f"   OK -> dimensión del vector = {len(embedding)}")

    if len(embedding) != settings.ollama_embedding_dim:
        print(
            f"   ERROR -> se esperaba dimensión {settings.ollama_embedding_dim}, "
            f"se recibió {len(embedding)}"
        )
        return 1

    print("3. Guardando y recuperando embedding en embedding_samples...")
    async with get_db_connection(settings) as conn, conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO embedding_samples (tenant_id, content, model_name, embedding)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (
                settings.nova_default_tenant_id,
                sample_text,
                settings.ollama_embedding_model,
                Vector(embedding),
            ),
        )
        inserted = await cur.fetchone()
        assert inserted is not None
        sample_id = inserted["id"]

        await cur.execute(
            """
            SELECT id, content, 1 - (embedding <=> %s) AS similarity
            FROM embedding_samples
            WHERE tenant_id = %s
            ORDER BY embedding <=> %s
            LIMIT 1
            """,
            (Vector(embedding), settings.nova_default_tenant_id, Vector(embedding)),
        )
        found = await cur.fetchone()
        assert found is not None
        await conn.commit()

    print(
        f"   OK -> guardado id={sample_id}, recuperado id={found['id']}, "
        f"similitud={float(found['similarity']):.4f}"
    )
    print("\nFase 0 verificada correctamente.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
