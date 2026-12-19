"""Capa 3: Búsqueda vectorial (pgvector + HNSW), caché no personal (H4) y RAG autocrítico."""

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import structlog
from pgvector import Vector
from pydantic import BaseModel, Field

from nova.config import Settings, get_settings
from nova.infra.models_gateway import ChatMessage, ModelGateway, ModelUnavailableError

logger = structlog.get_logger(__name__)

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]

NON_PERSONAL_SCOPES: frozenset[str] = frozenset({"politica", "catalogo", "faq", "horario"})
DEFAULT_MIN_SIMILARITY = 0.45
DEFAULT_CACHE_TTL_SECONDS = 3600

ABSTENTION_REPLY = (
    "No tengo esa información confirmada en nuestras políticas ni en el catálogo actual. "
    "¿Deseas que te conecte con una persona de nuestro equipo para ayudarte?"
)

_PERSONAL_QUERY_PATTERN = re.compile(
    r"\b(mi pedido|mi paquete|mi orden|mi compra|mi pago|mi comprobante|"
    r"mi reembolso|mi cuenta|mi direccion|mi envio|mis pedidos)\b"
)


class RetrievedChunk(BaseModel):
    """Fragmento recuperado desde knowledge_chunks con su puntaje de similitud coseno."""

    chunk_id: int
    doc_key: str
    category: str
    doc_version: int
    title: str
    content: str
    similarity: float


class RagAnswer(BaseModel):
    """Resultado del pipeline de RAG autocrítico."""

    answer: str
    grounded: bool
    abstained: bool
    from_cache: bool = False
    sources: list[RetrievedChunk] = Field(default_factory=list)
    corpus_fingerprint: str = ""
    critique_reason: str = ""


def _normalize_query(query: str) -> str:
    decomposed = unicodedata.normalize("NFKD", query.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]", " ", no_accents)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_personal_query(query: str) -> bool:
    """Detecta consultas personales que NUNCA deben usar caché compartida (H4)."""
    return bool(_PERSONAL_QUERY_PATTERN.search(_normalize_query(query)))


def compute_query_hash(query: str) -> str:
    """Hash estable para clave de caché no personal."""
    return hashlib.sha256(_normalize_query(query).encode("utf-8")).hexdigest()


def extract_numbers(text: str) -> set[str]:
    """Extrae cifras numéricas normalizadas para verificación contra evidencia."""
    return set(re.findall(r"\b\d+(?:[.,]\d+)?\b", text))


def has_ungrounded_numbers(answer: str, evidence_chunks: list[RetrievedChunk]) -> bool:
    """Comprueba si la respuesta contiene números que no existen en la evidencia recuperada."""
    answer_nums = extract_numbers(answer)
    if not answer_nums:
        return False
    evidence_text = " ".join(c.content for c in evidence_chunks)
    evidence_nums = extract_numbers(evidence_text)
    return not answer_nums.issubset(evidence_nums)


async def get_corpus_fingerprint(
    conn: AsyncConn,
    *,
    tenant_id: str,
    categories: list[str] | None = None,
) -> str:
    """Genera huella SHA-256 de las versiones activas de documentos del inquilino."""
    async with conn.cursor() as cur:
        if categories:
            await cur.execute(
                """
                SELECT doc_key, version, content_sha256
                FROM knowledge_documents
                WHERE tenant_id = %s AND active = TRUE AND category = ANY(%s)
                ORDER BY doc_key ASC, version ASC
                """,
                (tenant_id, categories),
            )
        else:
            await cur.execute(
                """
                SELECT doc_key, version, content_sha256
                FROM knowledge_documents
                WHERE tenant_id = %s AND active = TRUE
                ORDER BY doc_key ASC, version ASC
                """,
                (tenant_id,),
            )
        rows = await cur.fetchall()

    parts = [f"{r['doc_key']}:v{r['version']}:{r['content_sha256']}" for r in rows]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


async def lookup_non_personal_cache(
    conn: AsyncConn,
    *,
    tenant_id: str,
    scope: str,
    query: str,
    corpus_fingerprint: str,
) -> RagAnswer | None:
    """Busca respuesta en caché compartida SOLO para contenido no personal (H4)."""
    if scope not in NON_PERSONAL_SCOPES:
        raise ValueError(f"Scope de caché no permitido (posible dato personal): {scope}")
    if is_personal_query(query):
        return None

    q_hash = compute_query_hash(query)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, response_text, sources_json
            FROM non_personal_cache
            WHERE tenant_id = %s
              AND cache_scope = %s
              AND query_hash = %s
              AND corpus_fingerprint = %s
              AND expires_at > NOW()
            LIMIT 1
            """,
            (tenant_id, scope, q_hash, corpus_fingerprint),
        )
        row = await cur.fetchone()
        if row is None:
            return None

        await cur.execute(
            "UPDATE non_personal_cache SET hit_count = hit_count + 1 WHERE id = %s",
            (row["id"],),
        )

    raw_sources = row.get("sources_json") or []
    sources = [RetrievedChunk.model_validate(item) for item in raw_sources]
    return RagAnswer(
        answer=str(row["response_text"]),
        grounded=True,
        abstained=False,
        from_cache=True,
        sources=sources,
        corpus_fingerprint=corpus_fingerprint,
        critique_reason="cache_hit",
    )


async def store_non_personal_cache(
    conn: AsyncConn,
    *,
    tenant_id: str,
    scope: str,
    query: str,
    corpus_fingerprint: str,
    response_text: str,
    sources: list[RetrievedChunk],
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
) -> None:
    """Guarda una respuesta verificada en la caché compartida no personal (H4)."""
    if scope not in NON_PERSONAL_SCOPES:
        raise ValueError(f"Scope de caché no permitido (posible dato personal): {scope}")
    if is_personal_query(query):
        return

    q_hash = compute_query_hash(query)
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    sources_json = json.dumps([s.model_dump(mode="json") for s in sources])

    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO non_personal_cache (
                tenant_id,
                cache_scope,
                query_hash,
                corpus_fingerprint,
                response_text,
                sources_json,
                expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (tenant_id, cache_scope, query_hash, corpus_fingerprint)
            DO UPDATE SET
                response_text = EXCLUDED.response_text,
                sources_json = EXCLUDED.sources_json,
                expires_at = EXCLUDED.expires_at
            """,
            (
                tenant_id,
                scope,
                q_hash,
                corpus_fingerprint,
                response_text,
                sources_json,
                expires_at,
            ),
        )


async def search_knowledge_chunks_by_vector(
    conn: AsyncConn,
    *,
    query_vec: Vector,
    tenant_id: str,
    categories: list[str] | None = None,
    top_k: int = 4,
    min_similarity: float = DEFAULT_MIN_SIMILARITY,
) -> list[RetrievedChunk]:
    """Busca fragmentos activos usando un embedding ya calculado fuera de la transacción."""
    async with conn.cursor() as cur:
        if categories:
            await cur.execute(
                """
                SELECT
                    kc.id AS chunk_id,
                    kc.doc_key,
                    kc.category,
                    kc.doc_version,
                    kd.title,
                    kc.content,
                    1 - (kc.embedding <=> %s) AS similarity
                FROM knowledge_chunks kc
                JOIN knowledge_documents kd ON kd.id = kc.document_id
                WHERE kc.tenant_id = %s
                  AND kd.active = TRUE
                  AND kc.category = ANY(%s)
                ORDER BY kc.embedding <=> %s
                LIMIT %s
                """,
                (query_vec, tenant_id, categories, query_vec, top_k),
            )
        else:
            await cur.execute(
                """
                SELECT
                    kc.id AS chunk_id,
                    kc.doc_key,
                    kc.category,
                    kc.doc_version,
                    kd.title,
                    kc.content,
                    1 - (kc.embedding <=> %s) AS similarity
                FROM knowledge_chunks kc
                JOIN knowledge_documents kd ON kd.id = kc.document_id
                WHERE kc.tenant_id = %s
                  AND kd.active = TRUE
                ORDER BY kc.embedding <=> %s
                LIMIT %s
                """,
                (query_vec, tenant_id, query_vec, top_k),
            )
        rows = await cur.fetchall()

    results: list[RetrievedChunk] = []
    for row in rows:
        sim = float(row["similarity"])
        if sim >= min_similarity:
            results.append(
                RetrievedChunk(
                    chunk_id=int(row["chunk_id"]),
                    doc_key=str(row["doc_key"]),
                    category=str(row["category"]),
                    doc_version=int(row["doc_version"]),
                    title=str(row["title"]),
                    content=str(row["content"]),
                    similarity=sim,
                )
            )
    return results


async def search_knowledge_chunks(
    conn: AsyncConn,
    *,
    gateway: ModelGateway,
    tenant_id: str,
    query: str,
    categories: list[str] | None = None,
    top_k: int = 4,
    min_similarity: float = DEFAULT_MIN_SIMILARITY,
) -> list[RetrievedChunk]:
    """Busca fragmentos activos por similitud coseno en pgvector (HNSW) filtrando por umbral."""
    query_embedding = await gateway.embed(query)
    return await search_knowledge_chunks_by_vector(
        conn,
        query_vec=Vector(query_embedding),
        tenant_id=tenant_id,
        categories=categories,
        top_k=top_k,
        min_similarity=min_similarity,
    )


class SelfCorrectiveRagService:
    """Pipeline de RAG autocrítico: caché por versión -> pgvector -> autocrítica -> verificación."""

    def __init__(
        self,
        *,
        gateway: ModelGateway,
        settings: Settings | None = None,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
    ) -> None:
        self._gateway = gateway
        self._settings = settings or get_settings()
        self._min_similarity = min_similarity

    async def answer(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        query: str,
        scope: str = "politica",
        categories: list[str] | None = None,
        top_k: int = 4,
        min_similarity: float | None = None,
        use_cache: bool = True,
    ) -> RagAnswer:
        """Responde usando únicamente evidencia verificada; abstiene si no hay soporte real."""
        threshold = self._min_similarity if min_similarity is None else min_similarity
        fingerprint = await get_corpus_fingerprint(
            conn,
            tenant_id=tenant_id,
            categories=categories,
        )

        # 1. Caché compartida SOLO si es no personal y corresponde a la versión actual del corpus
        can_cache = use_cache and scope in NON_PERSONAL_SCOPES and not is_personal_query(query)
        if can_cache:
            cached = await lookup_non_personal_cache(
                conn,
                tenant_id=tenant_id,
                scope=scope,
                query=query,
                corpus_fingerprint=fingerprint,
            )
            if cached is not None:
                return cached

        # 2. Recuperación vectorial con umbral de similitud
        chunks = await search_knowledge_chunks(
            conn,
            gateway=self._gateway,
            tenant_id=tenant_id,
            query=query,
            categories=categories,
            top_k=top_k,
            min_similarity=threshold,
        )
        if not chunks:
            return RagAnswer(
                answer=ABSTENTION_REPLY,
                grounded=False,
                abstained=True,
                sources=[],
                corpus_fingerprint=fingerprint,
                critique_reason="below_similarity_threshold",
            )

        # 3. Generación + autocrítica en JSON estructurado
        evidence_block = "\n\n".join(
            f"[{c.doc_key} v{c.doc_version} | sim={c.similarity:.2f}] {c.title}:\n{c.content}"
            for c in chunks
        )
        system_msg = ChatMessage(
            role="system",
            content=(
                "Eres un verificador y redactor de respuestas basado estrictamente en evidencia.\n"
                "Reglas:\n"
                "1. Evalúa si los FRAGMENTOS OFICIALES realmente responden la PREGUNTA.\n"
                "2. Si NO contienen la información necesaria, devuelve supported=false.\n"
                "3. Si SÍ la contienen, devuelve supported=true y redacta una respuesta concisa "
                "en español usando SOLO cifras y datos exactos de los fragmentos.\n"
                "4. NUNCA inventes precios, límites ni políticas. NUNCA recomiendes competencia.\n"
                "Responde SOLO JSON válido con el formato:\n"
                '{"supported": true/false, "answer": "<texto>", "reason": "<motivo corto>"}'
            ),
        )
        user_msg = ChatMessage(
            role="user",
            content=f"FRAGMENTOS OFICIALES:\n{evidence_block}\n\nPREGUNTA:\n{query}",
        )

        try:
            resp = await self._gateway.chat(
                [system_msg, user_msg],
                model=self._settings.ollama_chat_model,
                temperature=0.0,
                json_mode=True,
                allow_fallback=True,
            )
            parsed = json.loads(resp.content)
            supported = bool(parsed.get("supported", False))
            candidate_answer = str(parsed.get("answer") or "").strip()
            reason = str(parsed.get("reason") or "self_critique")
        except (ModelUnavailableError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("rag_self_critique_failed", error=str(exc))
            return RagAnswer(
                answer=ABSTENTION_REPLY,
                grounded=False,
                abstained=True,
                sources=chunks,
                corpus_fingerprint=fingerprint,
                critique_reason=f"llm_error:{exc}",
            )

        if not supported or not candidate_answer:
            return RagAnswer(
                answer=ABSTENTION_REPLY,
                grounded=False,
                abstained=True,
                sources=chunks,
                corpus_fingerprint=fingerprint,
                critique_reason=f"not_supported:{reason}",
            )

        # 4. Verificación en código: ninguna cifra inventada fuera de la evidencia
        if has_ungrounded_numbers(candidate_answer, chunks):
            logger.warning(
                "rag_ungrounded_numbers_blocked",
                query=query,
                answer_numbers=sorted(extract_numbers(candidate_answer)),
            )
            return RagAnswer(
                answer=ABSTENTION_REPLY,
                grounded=False,
                abstained=True,
                sources=chunks,
                corpus_fingerprint=fingerprint,
                critique_reason="ungrounded_numbers_rejected",
            )

        if can_cache:
            await store_non_personal_cache(
                conn,
                tenant_id=tenant_id,
                scope=scope,
                query=query,
                corpus_fingerprint=fingerprint,
                response_text=candidate_answer,
                sources=chunks,
            )

        return RagAnswer(
            answer=candidate_answer,
            grounded=True,
            abstained=False,
            from_cache=False,
            sources=chunks,
            corpus_fingerprint=fingerprint,
            critique_reason=reason,
        )

    async def _critique_and_verify(
        self,
        *,
        query: str,
        chunks: list[RetrievedChunk],
        fingerprint: str,
    ) -> tuple[RagAnswer | None, str, str]:
        """Ejecuta LLM + verificación numérica sin conexión de BD abierta."""
        evidence_block = "\n\n".join(
            f"[{c.doc_key} v{c.doc_version} | sim={c.similarity:.2f}] {c.title}:\n{c.content}"
            for c in chunks
        )
        system_msg = ChatMessage(
            role="system",
            content=(
                "Eres un verificador y redactor de respuestas basado estrictamente en evidencia.\n"
                "Reglas:\n"
                "1. Evalúa si los FRAGMENTOS OFICIALES realmente responden la PREGUNTA.\n"
                "2. Si NO contienen la información necesaria, devuelve supported=false.\n"
                "3. Si SÍ la contienen, devuelve supported=true y redacta una respuesta concisa "
                "en español usando SOLO cifras y datos exactos de los fragmentos.\n"
                "4. NUNCA inventes precios, límites ni políticas. NUNCA recomiendes competencia.\n"
                "Responde SOLO JSON válido con el formato:\n"
                '{"supported": true/false, "answer": "<texto>", "reason": "<motivo corto>"}'
            ),
        )
        user_msg = ChatMessage(
            role="user",
            content=f"FRAGMENTOS OFICIALES:\n{evidence_block}\n\nPREGUNTA:\n{query}",
        )

        try:
            resp = await self._gateway.chat(
                [system_msg, user_msg],
                model=self._settings.ollama_chat_model,
                temperature=0.0,
                json_mode=True,
                allow_fallback=True,
            )
            parsed = json.loads(resp.content)
            supported = bool(parsed.get("supported", False))
            candidate_answer = str(parsed.get("answer") or "").strip()
            reason = str(parsed.get("reason") or "self_critique")
        except (ModelUnavailableError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("rag_self_critique_failed", error=str(exc))
            return (
                RagAnswer(
                    answer=ABSTENTION_REPLY,
                    grounded=False,
                    abstained=True,
                    sources=chunks,
                    corpus_fingerprint=fingerprint,
                    critique_reason=f"llm_error:{exc}",
                ),
                "",
                "",
            )

        if not supported or not candidate_answer:
            return (
                RagAnswer(
                    answer=ABSTENTION_REPLY,
                    grounded=False,
                    abstained=True,
                    sources=chunks,
                    corpus_fingerprint=fingerprint,
                    critique_reason=f"not_supported:{reason}",
                ),
                "",
                "",
            )

        if has_ungrounded_numbers(candidate_answer, chunks):
            logger.warning(
                "rag_ungrounded_numbers_blocked",
                query=query,
                answer_numbers=sorted(extract_numbers(candidate_answer)),
            )
            return (
                RagAnswer(
                    answer=ABSTENTION_REPLY,
                    grounded=False,
                    abstained=True,
                    sources=chunks,
                    corpus_fingerprint=fingerprint,
                    critique_reason="ungrounded_numbers_rejected",
                ),
                "",
                "",
            )

        return None, candidate_answer, reason

    async def answer_detached(
        self,
        settings: Settings,
        *,
        tenant_id: str,
        query: str,
        scope: str = "politica",
        categories: list[str] | None = None,
        top_k: int = 4,
        min_similarity: float | None = None,
        use_cache: bool = True,
    ) -> RagAnswer:
        """Pipeline RAG sin mantener transacciones abiertas durante embed() o chat()."""
        from nova.infra.db import get_db_connection

        threshold = self._min_similarity if min_similarity is None else min_similarity
        can_cache = use_cache and scope in NON_PERSONAL_SCOPES and not is_personal_query(query)

        # 1. Lectura corta: huella del corpus y caché no personal.
        async with get_db_connection(settings, register_pgvector=False) as conn:
            fingerprint = await get_corpus_fingerprint(
                conn, tenant_id=tenant_id, categories=categories
            )
            if can_cache:
                cached = await lookup_non_personal_cache(
                    conn,
                    tenant_id=tenant_id,
                    scope=scope,
                    query=query,
                    corpus_fingerprint=fingerprint,
                )
                await conn.commit()
                if cached is not None:
                    return cached

        # 2. Embedding fuera de cualquier conexión de BD.
        query_vec = Vector(await self._gateway.embed(query))

        # 3. Lectura corta en pgvector.
        async with get_db_connection(settings, register_pgvector=True) as conn:
            chunks = await search_knowledge_chunks_by_vector(
                conn,
                query_vec=query_vec,
                tenant_id=tenant_id,
                categories=categories,
                top_k=top_k,
                min_similarity=threshold,
            )
        if not chunks:
            return RagAnswer(
                answer=ABSTENTION_REPLY,
                grounded=False,
                abstained=True,
                sources=[],
                corpus_fingerprint=fingerprint,
                critique_reason="below_similarity_threshold",
            )

        # 4. Autocrítica LLM y verificación numérica fuera de la BD.
        abstained, candidate_answer, reason = await self._critique_and_verify(
            query=query, chunks=chunks, fingerprint=fingerprint
        )
        if abstained is not None:
            return abstained

        # 5. Escritura corta en caché no personal.
        if can_cache:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await store_non_personal_cache(
                    conn,
                    tenant_id=tenant_id,
                    scope=scope,
                    query=query,
                    corpus_fingerprint=fingerprint,
                    response_text=candidate_answer,
                    sources=chunks,
                )
                await conn.commit()

        return RagAnswer(
            answer=candidate_answer,
            grounded=True,
            abstained=False,
            from_cache=False,
            sources=chunks,
            corpus_fingerprint=fingerprint,
            critique_reason=reason,
        )
