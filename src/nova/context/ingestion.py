"""Capa 3: Chunking determinista e ingesta versionada de catálogo y políticas en pgvector."""

import hashlib
import json
import re
from typing import Any, Literal

import psycopg
from pgvector import Vector
from pydantic import BaseModel, Field

from nova.infra.models_gateway import ModelGateway

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
DocumentCategory = Literal["politica", "catalogo", "faq", "horario"]


class KnowledgeDocumentInput(BaseModel):
    """Documento de entrada para ingesta en la base de conocimiento."""

    doc_key: str = Field(..., min_length=1, max_length=128)
    category: DocumentCategory
    title: str = Field(..., min_length=1, max_length=256)
    content: str = Field(..., min_length=1)
    language: str = "es"
    metadata: dict[str, Any] = Field(default_factory=dict)


class IngestResult(BaseModel):
    """Resultado de ingerir un documento versionado."""

    document_id: int
    doc_key: str
    version: int
    chunks_created: int
    skipped_unchanged: bool = False


def compute_content_sha256(content: str) -> str:
    """Calcula hash SHA-256 normalizado del contenido del documento."""
    normalized = content.strip().replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def chunk_text(
    text: str,
    *,
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> list[str]:
    """Divide un documento en fragmentos respetando párrafos y oraciones."""
    cleaned = re.sub(r"\r\n?", "\n", text).strip()
    if not cleaned:
        return []
    if chunk_size <= chunk_overlap:
        raise ValueError("chunk_size debe ser mayor que chunk_overlap")

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    chunks: list[str] = []
    current = ""

    def _flush_long_block(block: str) -> None:
        nonlocal current
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", block) if s.strip()]
        for sent in sentences:
            if len(sent) > chunk_size:
                if current:
                    chunks.append(current.strip())
                    current = ""
                step = chunk_size - chunk_overlap
                for start in range(0, len(sent), step):
                    piece = sent[start : start + chunk_size].strip()
                    if piece:
                        chunks.append(piece)
                continue

            candidate = f"{current} {sent}".strip() if current else sent
            if len(candidate) <= chunk_size:
                current = candidate
            else:
                if current:
                    chunks.append(current.strip())
                tail = current[-chunk_overlap:].strip() if chunk_overlap > 0 and current else ""
                current = f"{tail} {sent}".strip() if tail else sent

    for para in paragraphs:
        if len(para) > chunk_size:
            _flush_long_block(para)
            continue

        candidate = f"{current}\n\n{para}".strip() if current else para
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            if current:
                chunks.append(current.strip())
            tail = current[-chunk_overlap:].strip() if chunk_overlap > 0 and current else ""
            current = f"{tail}\n\n{para}".strip() if tail else para

    if current.strip():
        chunks.append(current.strip())

    return chunks


async def ingest_document(
    conn: AsyncConn,
    *,
    gateway: ModelGateway,
    tenant_id: str,
    doc: KnowledgeDocumentInput,
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> IngestResult:
    """Ingiere o actualiza un documento versionado, generando embeddings con pgvector."""
    content_hash = compute_content_sha256(doc.content)

    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, version, content_sha256
            FROM knowledge_documents
            WHERE tenant_id = %s AND doc_key = %s AND active = TRUE
            ORDER BY version DESC
            LIMIT 1
            """,
            (tenant_id, doc.doc_key),
        )
        active_row = await cur.fetchone()
        if active_row is not None and active_row["content_sha256"] == content_hash:
            return IngestResult(
                document_id=int(active_row["id"]),
                doc_key=doc.doc_key,
                version=int(active_row["version"]),
                chunks_created=0,
                skipped_unchanged=True,
            )

        await cur.execute(
            """
            SELECT COALESCE(MAX(version), 0) AS max_ver
            FROM knowledge_documents
            WHERE tenant_id = %s AND doc_key = %s
            """,
            (tenant_id, doc.doc_key),
        )
        max_row = await cur.fetchone()
        next_version = int(max_row["max_ver"]) + 1 if max_row is not None else 1

        # Desactivar versiones anteriores del mismo doc_key
        await cur.execute(
            """
            UPDATE knowledge_documents
            SET active = FALSE
            WHERE tenant_id = %s AND doc_key = %s AND active = TRUE
            """,
            (tenant_id, doc.doc_key),
        )

        await cur.execute(
            """
            INSERT INTO knowledge_documents (
                tenant_id, doc_key, category, title, version, language, content_sha256, active
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
            RETURNING id
            """,
            (
                tenant_id,
                doc.doc_key,
                doc.category,
                doc.title,
                next_version,
                doc.language,
                content_hash,
            ),
        )
        doc_row = await cur.fetchone()
        assert doc_row is not None
        document_id = int(doc_row["id"])

    chunks = chunk_text(doc.content, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    embeddings = [await gateway.embed(chunk) for chunk in chunks]

    async with conn.cursor() as cur:
        for idx, (chunk, emb) in enumerate(zip(chunks, embeddings, strict=True)):
            meta = {**doc.metadata, "title": doc.title, "language": doc.language}
            await cur.execute(
                """
                INSERT INTO knowledge_chunks (
                    tenant_id,
                    document_id,
                    doc_key,
                    category,
                    doc_version,
                    chunk_index,
                    content,
                    metadata_json,
                    embedding
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                """,
                (
                    tenant_id,
                    document_id,
                    doc.doc_key,
                    doc.category,
                    next_version,
                    idx,
                    chunk,
                    json.dumps(meta),
                    Vector(emb),
                ),
            )

    return IngestResult(
        document_id=document_id,
        doc_key=doc.doc_key,
        version=next_version,
        chunks_created=len(chunks),
        skipped_unchanged=False,
    )


def get_default_seed_documents() -> list[KnowledgeDocumentInput]:
    """Documentos base de políticas y catálogo de referencia para desarrollo y evals."""
    return [
        KnowledgeDocumentInput(
            doc_key="politica_reembolsos",
            category="politica",
            title="Política de Reembolsos y Devoluciones",
            content=(
                "Política oficial de reembolsos: el límite máximo de reembolso directo por "
                "solicitud es de 50 dólares estadounidenses (USD 50). Toda solicitud de reembolso "
                "debe registrarse dentro de los 7 días calendario posteriores a la entrega y "
                "siempre requiere aprobación y ejecución de una persona del equipo de soporte. "
                "El asistente virtual nunca aprueba ni transfiere reembolsos de forma automática."
            ),
        ),
        KnowledgeDocumentInput(
            doc_key="horarios_y_ubicacion",
            category="horario",
            title="Horarios de Atención y Recojo en Tienda",
            content=(
                "Horario de atención humana y recojo en tienda: lunes a sábado de 9:00 a 19:00. "
                "Domingos y feriados la tienda permanece cerrada. El recojo en tienda no tiene "
                "costo adicional y se realiza presentando el código de pedido confirmado."
            ),
        ),
        KnowledgeDocumentInput(
            doc_key="politica_envios",
            category="politica",
            title="Política de Envíos y Despacho",
            content=(
                "Ofrecemos envío por delivery local con tarifa calculada desde nuestro sistema "
                "según la zona de entrega, así como recojo gratuito en tienda. Los pedidos "
                "pagados y confirmados antes de las 15:00 se despachan el mismo día hábil. "
                "Trabajamos exclusivamente con nuestra red logística propia y no recomendamos "
                "empresas de envío externas."
            ),
        ),
        KnowledgeDocumentInput(
            doc_key="catalogo_base",
            category="catalogo",
            title="Catálogo Base de Productos",
            content=(
                "Productos destacados del catálogo:\n\n"
                "- Mochila Urbana Impermeable (SKU: MOCH-001): compartimento acolchado para "
                "laptop de 15 pulgadas, color negro, precio referencial USD 35.\n\n"
                "- Audífonos Inalámbricos Studio (SKU: AUD-002): cancelación pasiva de ruido, "
                "batería de 24 horas, precio referencial USD 45.\n\n"
                "- Cafetera Prensa Francesa 600ml (SKU: CAF-003): vidrio borosilicato y acero "
                "inoxidable, precio referencial USD 28."
            ),
        ),
    ]
