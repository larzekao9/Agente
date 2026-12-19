"""La conversación de cada cliente, partida en fragmentos con su vector, para buscar por sentido.

Siempre se filtra por negocio y por cliente: nadie recibe fragmentos de otro.
"""

import re
from typing import Any

import psycopg
import structlog

from nova.infra.models_gateway import ModelGateway
from nova.memory.privacy import (
    acquire_customer_privacy_fence,
    customer_privacy_version,
)
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]

MIN_CHARS = 8  # «sí», «ok» u «hola» no dicen de qué se habla.
CHUNK_CHARS = 400
# Medido con bge-m3: lo relacionado ronda 0,65 y lo que no tiene que ver, 0,44.
MIN_SIMILARITY = 0.55
MAX_PENDING = 60


def fragments(text: str) -> list[str]:
    """Trozos de tamaño parecido, cortando entre frases o renglones."""
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text.strip()):
        sentence = sentence.strip()
        if not sentence:
            continue
        if current and len(current) + len(sentence) + 1 > CHUNK_CHARS:
            pieces.append(current)
            current = ""
        current = f"{current} {sentence}".strip()
    if current:
        pieces.append(current)
    return [p[:CHUNK_CHARS] for p in pieces if len(p) >= MIN_CHARS]


def to_vector(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in values) + "]"


async def index_conversation(
    conn: AsyncConn,
    gateway: ModelGateway,
    *,
    tenant_id: str,
    conversation_db_id: int,
    customer_id: int,
    exclude_inbox_ids: list[int],
    keep_days: int = 0,
) -> int:
    """Guarda los fragmentos de los mensajes que todavía no tienen vector."""
    privacy_version = await customer_privacy_version(
        conn, tenant_id=tenant_id, customer_id=customer_id
    )
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT source, source_id, role, body, said_at FROM (
                SELECT 'inbox' AS source, id AS source_id, 'user' AS role,
                       text_body AS body, created_at AS said_at
                FROM inbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND message_type <> 'reaction' AND NOT (id = ANY(%(skip)s))
                UNION ALL
                SELECT 'outbox', id, 'assistant',
                       COALESCE(payload_json->>'text', payload_json->>'caption'), created_at
                FROM outbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND status = 'sent'
            ) AS m
            WHERE length(COALESCE(body, '')) >= %(min)s
              AND said_at > COALESCE(
                      (SELECT forgotten_before FROM conversations WHERE id = %(conv)s),
                      '-infinity'::timestamptz)
              AND (%(days)s = 0 OR said_at > now() - make_interval(days => %(days)s))
              AND NOT EXISTS (
                SELECT 1 FROM conversation_vectors v
                WHERE v.tenant_id = %(tenant)s AND v.source = m.source
                  AND v.source_id = m.source_id
            )
            ORDER BY said_at DESC
            LIMIT %(limit)s
            """,
            {
                "tenant": tenant_id,
                "conv": conversation_db_id,
                "skip": exclude_inbox_ids,
                "min": MIN_CHARS,
                "limit": MAX_PENDING,
                "days": keep_days,
            },
        )
        rows = await cur.fetchall()

    saved = 0
    if not rows:
        return saved
    if (
        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        != privacy_version
    ):
        return 0
    for row in rows:
        for index, piece in enumerate(fragments(mask_pii(str(row["body"])))):
            vector = to_vector(await gateway.embed(piece))
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO conversation_vectors (
                        tenant_id, customer_id, conversation_id, source, source_id,
                        chunk_index, role, content, embedding, said_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        tenant_id,
                        customer_id,
                        conversation_db_id,
                        row["source"],
                        row["source_id"],
                        index,
                        row["role"],
                        piece,
                        vector,
                        row["said_at"],
                    ),
                )
            saved += 1
    return saved


async def search_conversation(
    conn: AsyncConn,
    gateway: ModelGateway,
    *,
    tenant_id: str,
    customer_id: int,
    query: str,
    recent: list[str],
    k: int = 4,
) -> list[str]:
    """Lo dicho antes por o a este cliente que se parece a lo que dice ahora."""
    if len(query.strip()) < MIN_CHARS:
        return []
    privacy_version = await customer_privacy_version(
        conn, tenant_id=tenant_id, customer_id=customer_id
    )
    vector = to_vector(await gateway.embed(query[:CHUNK_CHARS]))
    if (
        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        != privacy_version
    ):
        return []
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT role, content, said_at, 1 - (embedding <=> %s::vector) AS similarity
            FROM conversation_vectors
            WHERE tenant_id = %s AND customer_id = %s
            ORDER BY embedding <=> %s::vector
            LIMIT %s
            """,
            (vector, tenant_id, customer_id, vector, k * 4),
        )
        rows = await cur.fetchall()

    seen = {" ".join(text.split()) for text in recent}
    found: list[dict[str, Any]] = []
    for row in rows:
        content = " ".join(str(row["content"]).split())
        if float(str(row["similarity"])) < MIN_SIMILARITY or content in seen:
            continue
        if any(content in whole for whole in seen):
            continue
        seen.add(content)
        found.append(row)
        if len(found) == k:
            break
    found.sort(key=lambda r: r["said_at"])
    return [f"{r['role']}: {r['content']}" for r in found]


async def index_conversation_detached(
    settings: Any,
    gateway: ModelGateway,
    *,
    tenant_id: str,
    conversation_db_id: int,
    customer_id: int,
    exclude_inbox_ids: list[int],
    keep_days: int = 0,
    privacy_fence_held: bool = False,
) -> int:
    """Indexa fragmentos pendientes sin mantener transacciones abiertas durante embeddings."""
    from nova.infra.db import get_db_connection

    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT privacy_version FROM customers WHERE tenant_id = %s AND id = %s",
            (tenant_id, customer_id),
        )
        privacy_row = await cur.fetchone()
        if privacy_row is None:
            raise LookupError("Customer not found")
        privacy_version = int(str(privacy_row["privacy_version"]))
        await cur.execute(
            """
            SELECT source, source_id, role, body, said_at FROM (
                SELECT 'inbox' AS source, id AS source_id, 'user' AS role,
                       text_body AS body, created_at AS said_at
                FROM inbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND message_type <> 'reaction' AND NOT (id = ANY(%(skip)s))
                UNION ALL
                SELECT 'outbox', id, 'assistant',
                       COALESCE(payload_json->>'text', payload_json->>'caption'), created_at
                FROM outbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND status = 'sent'
            ) AS m
            WHERE length(COALESCE(body, '')) >= %(min)s
              AND said_at > COALESCE(
                      (SELECT forgotten_before FROM conversations
                       WHERE id = %(conv)s AND tenant_id = %(tenant)s),
                      '-infinity'::timestamptz)
              AND (%(days)s = 0 OR said_at > now() - make_interval(days => %(days)s))
              AND NOT EXISTS (
                SELECT 1 FROM conversation_vectors v
                WHERE v.tenant_id = %(tenant)s AND v.source = m.source
                  AND v.source_id = m.source_id
            )
            ORDER BY said_at DESC
            LIMIT %(limit)s
            """,
            {
                "tenant": tenant_id,
                "conv": conversation_db_id,
                "skip": exclude_inbox_ids,
                "min": MIN_CHARS,
                "limit": MAX_PENDING,
                "days": keep_days,
            },
        )
        rows = list(await cur.fetchall())

    if not rows:
        return 0

    prepared: list[tuple[Any, int, str, str]] = []
    for row in rows:
        for index, piece in enumerate(fragments(mask_pii(str(row["body"])))):
            vector = to_vector(await gateway.embed(piece))
            prepared.append((row, index, piece, vector))

    if not prepared:
        return 0

    saved = 0
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        current_privacy_version = await acquire_customer_privacy_fence(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            privacy_fence_held=privacy_fence_held,
        )
        if current_privacy_version != privacy_version:
            await conn.rollback()
            return 0
        for row, index, piece, vector in prepared:
            await cur.execute(
                """
                INSERT INTO conversation_vectors (
                    tenant_id, customer_id, conversation_id, source, source_id,
                    chunk_index, role, content, embedding, said_at
                )
                SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s
                WHERE %s > COALESCE(
                    (SELECT forgotten_before FROM conversations
                     WHERE id = %s AND tenant_id = %s),
                    '-infinity'::timestamptz
                )
                ON CONFLICT DO NOTHING
                """,
                (
                    tenant_id,
                    customer_id,
                    conversation_db_id,
                    row["source"],
                    row["source_id"],
                    index,
                    row["role"],
                    piece,
                    vector,
                    row["said_at"],
                    row["said_at"],
                    conversation_db_id,
                    tenant_id,
                ),
            )
            saved += cur.rowcount
        await conn.commit()
    return saved


async def search_conversation_detached(
    settings: Any,
    gateway: ModelGateway,
    *,
    tenant_id: str,
    customer_id: int,
    query: str,
    recent: list[str],
    k: int = 4,
) -> list[str]:
    """Calcula el embedding fuera de la BD antes de abrir una lectura corta de pgvector."""
    if len(query.strip()) < MIN_CHARS:
        return []
    from nova.infra.db import get_db_connection

    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT privacy_version FROM customers WHERE tenant_id = %s AND id = %s",
            (tenant_id, customer_id),
        )
        privacy_row = await cur.fetchone()
        if privacy_row is None:
            raise LookupError("Customer not found")
        privacy_version = int(str(privacy_row["privacy_version"]))

    vector = to_vector(await gateway.embed(query[:CHUNK_CHARS]))
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT privacy_version FROM customers
            WHERE tenant_id = %s AND id = %s
            FOR SHARE
            """,
            (tenant_id, customer_id),
        )
        current = await cur.fetchone()
        if current is None:
            raise LookupError("Customer not found")
        if int(str(current["privacy_version"])) != privacy_version:
            await conn.rollback()
            return []
        await cur.execute(
            """
            SELECT role, content, said_at, 1 - (embedding <=> %s::vector) AS similarity
            FROM conversation_vectors
            WHERE tenant_id = %s AND customer_id = %s
            ORDER BY embedding <=> %s::vector
            LIMIT %s
            """,
            (vector, tenant_id, customer_id, vector, k * 4),
        )
        rows = list(await cur.fetchall())

    seen = {" ".join(text.split()) for text in recent}
    found: list[dict[str, Any]] = []
    for row in rows:
        content = " ".join(str(row["content"]).split())
        if float(str(row["similarity"])) < MIN_SIMILARITY or content in seen:
            continue
        if any(content in whole for whole in seen):
            continue
        seen.add(content)
        found.append(row)
        if len(found) == k:
            break
    found.sort(key=lambda r: r["said_at"])
    return [f"{r['role']}: {r['content']}" for r in found]
