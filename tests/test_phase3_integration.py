"""Pruebas de integración de Fase 3: pgvector HNSW, recall, política 50 USD, abstención y caché."""

import uuid

import pytest

from nova.config import get_settings
from nova.context.ingestion import (
    KnowledgeDocumentInput,
    get_default_seed_documents,
    ingest_document,
)
from nova.context.rag import (
    SelfCorrectiveRagService,
    lookup_non_personal_cache,
    search_knowledge_chunks,
)
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import get_model_gateway


@pytest.mark.integration
async def test_phase3_rag_recall_policy_50_abstention_and_versioned_cache() -> None:
    """Verifica todos los criterios de aceptación de Fase 3 contra Postgres+pgvector y Ollama."""
    settings = get_settings()
    gateway = get_model_gateway(settings)
    rag = SelfCorrectiveRagService(gateway=gateway, settings=settings, min_similarity=0.45)
    tenant_id = f"tenant_rag_{uuid.uuid4().hex[:8]}"

    async with get_db_connection(settings, register_pgvector=True) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)",
                    (tenant_id, "RAG Test Tenant"),
                )

            # 1. Ingesta inicial de documentos semilla + idempotencia
            for doc in get_default_seed_documents():
                res = await ingest_document(conn, gateway=gateway, tenant_id=tenant_id, doc=doc)
                assert res.version == 1
                assert res.chunks_created >= 1
                assert res.skipped_unchanged is False

            # Re-ingesta sin cambios -> skipped_unchanged=True
            same_doc = get_default_seed_documents()[0]
            res_same = await ingest_document(
                conn, gateway=gateway, tenant_id=tenant_id, doc=same_doc
            )
            assert res_same.skipped_unchanged is True
            assert res_same.version == 1
            await conn.commit()

            # 2. Medición de Recall@3 sobre 6 consultas reales
            recall_cases: list[tuple[str, str]] = [
                ("¿Cuál es el límite máximo de reembolso?", "politica_reembolsos"),
                ("¿Cuántos días tengo para pedir devolución o reembolso?", "politica_reembolsos"),
                ("¿A qué hora abren y cierran la tienda?", "horarios_y_ubicacion"),
                ("¿El recojo en tienda tiene algún costo?", "horarios_y_ubicacion"),
                ("¿Cuándo se despachan los pedidos pagados?", "politica_envios"),
                ("¿Qué mochila impermeable venden en el catálogo?", "catalogo_base"),
            ]
            hits = 0
            for query, expected_doc_key in recall_cases:
                retrieved = await search_knowledge_chunks(
                    conn,
                    gateway=gateway,
                    tenant_id=tenant_id,
                    query=query,
                    top_k=3,
                    min_similarity=0.40,
                )
                if any(c.doc_key == expected_doc_key for c in retrieved):
                    hits += 1

            recall_at_3 = hits / len(recall_cases)
            assert recall_at_3 >= 0.83, f"Recall@3={recall_at_3:.2%} ({hits}/{len(recall_cases)})"

            # 3. Criterio: cita política real (50 y NO 500 dólares)
            policy_q = "¿Cuál es el límite máximo de reembolso en dólares?"
            ans_1 = await rag.answer(
                conn,
                tenant_id=tenant_id,
                query=policy_q,
                scope="politica",
                use_cache=True,
            )
            await conn.commit()
            assert ans_1.grounded is True
            assert ans_1.abstained is False
            assert ans_1.from_cache is False
            assert "50" in ans_1.answer
            assert "500" not in ans_1.answer

            # 4. Criterio: segunda consulta idéntica sirve desde caché no personal
            ans_cached = await rag.answer(
                conn,
                tenant_id=tenant_id,
                query=policy_q,
                scope="politica",
                use_cache=True,
            )
            assert ans_cached.from_cache is True
            assert ans_cached.answer == ans_1.answer

            # 5. Criterio: nueva versión del documento invalida la caché automáticamente
            updated_policy = KnowledgeDocumentInput(
                doc_key="politica_reembolsos",
                category="politica",
                title="Política de Reembolsos y Devoluciones",
                content=(
                    "Política oficial actualizada de reembolsos: el límite máximo de reembolso "
                    "es de 50 dólares estadounidenses (USD 50), con plazo ampliado a 10 días "
                    "calendario y aprobación obligatoria de una persona del equipo."
                ),
            )
            res_v2 = await ingest_document(
                conn, gateway=gateway, tenant_id=tenant_id, doc=updated_policy
            )
            assert res_v2.version == 2
            await conn.commit()

            ans_after_v2 = await rag.answer(
                conn,
                tenant_id=tenant_id,
                query=policy_q,
                scope="politica",
                use_cache=True,
            )
            assert ans_after_v2.from_cache is False
            assert ans_after_v2.corpus_fingerprint != ans_1.corpus_fingerprint

            # 6. Criterio: responde "no tengo esa información" cuando no hay evidencia
            ans_unknown = await rag.answer(
                conn,
                tenant_id=tenant_id,
                query="¿Venden bicicletas eléctricas plegables con panel solar marca Zetasol?",
                scope="catalogo",
                min_similarity=0.55,
                use_cache=False,
            )
            assert ans_unknown.abstained is True
            assert ans_unknown.grounded is False
            assert "no tengo esa información" in ans_unknown.answer.lower()

            # 7. Criterio H4: caché compartida rechaza scopes personales
            with pytest.raises(ValueError):
                await lookup_non_personal_cache(
                    conn,
                    tenant_id=tenant_id,
                    scope="pedido",
                    query="¿Dónde está mi paquete?",
                    corpus_fingerprint="abc",
                )
        finally:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM non_personal_cache WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute("DELETE FROM knowledge_chunks WHERE tenant_id = %s", (tenant_id,))
                await cur.execute(
                    "DELETE FROM knowledge_documents WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
