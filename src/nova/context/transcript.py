"""Historial de la conversación desde las bandejas de entrada y salida.

Incluye avisos escritos por código, avisos de pedidos del sistema y notas de voz transcritas.
"""

from typing import Any

import psycopg

from nova.security.fugas import sin_orden_interna
from nova.security.pii import mask_pii

MAX_TRANSCRIPT = 400
MAX_PIE_DE_FOTO = 100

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
