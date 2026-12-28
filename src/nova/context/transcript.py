"""Toda la conversación, tal como pasó: la memoria que comparten los especialistas.

Sale de las bandejas de entrada y de salida, así que incluye lo que no pasa por el grafo:
avisos escritos por código, avisos de pedidos del sistema y notas de voz transcritas.
"""

import re
from typing import Any

import psycopg

from nova.execution.commerce_flow import normalize, product_tokens
from nova.security.fugas import sin_orden_interna
from nova.security.pii import mask_pii

MAX_TRANSCRIPT = 400
MAX_PIE_DE_FOTO = 100

_BACK_REFERENCE_RE = re.compile(
    r"\b(antes|al principio|al inicio|hace rato|la otra vez|el otro dia|me dijiste|te dije|"
    r"te pedi|te habia|me habias|que vimos|que viamos|estabamos|mencionaste|recuerdas|acuerdas)\b"
)
PLACEHOLDERS = {
    "image": "[envió una foto]",
    "audio": "[envió una nota de voz que no se entendió]",
    "video": "[envió un video]",
    "document": "[envió un documento]",
}


async def load_transcript(
    conn: psycopg.AsyncConnection[dict[str, Any]],
    *,
    tenant_id: str,
    conversation_db_id: int,
    exclude_inbox_ids: list[int],
    keep_days: int = 0,
) -> list[dict[str, str]]:
    """Mensajes anteriores al turno actual, en orden, del cliente y de la tienda."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT role, kind, body, author_role, foto FROM (
                SELECT 'user' AS role, message_type AS kind, text_body AS body,
                       'customer' AS author_role, created_at, id, 0 AS side,
                       NULL AS foto
                FROM inbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND message_type <> 'reaction' AND NOT (id = ANY(%(skip)s))
                UNION ALL
                SELECT 'assistant', delivery_mode,
                       COALESCE(payload_json->>'text', payload_json->>'caption'),
                       author_role, created_at, id, 1, payload_json->>'foto'
                FROM outbox_messages
                WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
                  AND status <> 'failed'
                  -- El aviso de demora no es parte de la charla.
                  AND payload_json->>'aviso' IS DISTINCT FROM 'espera'
            ) AS everything
            WHERE created_at > COALESCE(
                      (SELECT forgotten_before FROM conversations WHERE id = %(conv)s),
                      '-infinity'::timestamptz)
              AND (%(days)s = 0 OR created_at > now() - make_interval(days => %(days)s))
            ORDER BY created_at DESC, side DESC, id DESC
            LIMIT %(limit)s
            """,
            {
                "tenant": tenant_id,
                "conv": conversation_db_id,
                "skip": exclude_inbox_ids,
                "limit": MAX_TRANSCRIPT,
                "days": keep_days,
            },
        )
        rows = await cur.fetchall()

    transcript: list[dict[str, str]] = []
    for row in reversed(rows):
        body = str(row["body"] or "").strip()
        if row["role"] == "assistant" and body and not (body := sin_orden_interna(body)):
            continue  # era solo una orden interna: si la IA la ve, la imita
        body = body or PLACEHOLDERS.get(str(row["kind"]), "")
        if (
            row["role"] == "assistant"
            and row["kind"] == "image"
            and len(body) <= MAX_PIE_DE_FOTO
            and "\n" not in body
            and not body.startswith("[")
        ):
            # Suelto, el agente lo tomaba por texto suyo y lo copiaba en sus respuestas.
            body = f"[envió una foto: {body}]"
        elif row.get("foto"):
            body = f"[envió una foto: {row['foto']}]\n{body}"
        if body:
            masked = mask_pii(body)
            if str(row["role"]) == "assistant" and str(row.get("author_role") or "") == "human":
                masked = f"[Persona del equipo] {masked}"
            transcript.append({"role": str(row["role"]), "content": masked})
    return transcript


def refers_back(text: str) -> bool:
    """¿Vuelve sobre algo que se habló antes?"""
    return bool(_BACK_REFERENCE_RE.search(normalize(text)))


def recall(
    messages: list[dict[str, str]],
    text: str,
    *,
    recent: int = 8,
    related: list[str] | None = None,
) -> list[str]:
    """Lo reciente tal cual y, si el cliente vuelve sobre algo, lo antiguo que lo explica."""
    lines = [f"{m['role']}: {m['content']}" for m in messages]
    older, latest = lines[:-recent], lines[-recent:]
    if related:
        # Lo que encontraron los vectores, también de otras conversaciones del mismo cliente.
        return [*(line for line in related if line not in latest), *latest]
    if not older:
        return latest
    wanted = set(product_tokens(normalize(text)))
    goes_back = refers_back(text)
    related = [line for line in older if wanted & set(product_tokens(normalize(line)))][-4:]
    if goes_back and not related:
        # «lo del principio» no nombra nada: se muestra cómo empezó la conversación.
        related = older[:4]
    return [*related, *latest]


def customer_said(messages: list[dict[str, str]], *, budget: int = 1800) -> str:
    """Todo lo que contó el cliente; si no cabe, el principio y lo último."""
    said = [" ".join(m["content"].split())[:120] for m in messages if m["role"] == "user"]
    joined = " | ".join(said)
    if len(joined) <= budget:
        return joined
    head = joined[: budget // 4].rsplit(" | ", 1)[0]
    tail = joined[-(budget - len(head)) :].split(" | ", 1)[-1]
    return f"{head} | … | {tail}"
