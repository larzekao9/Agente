"""Freno por cliente: un número que inunda no gasta modelo ni consultas al ARM.

Los mensajes se guardan igual; lo que se detiene es la respuesta. Se avisa una sola vez.
"""

from __future__ import annotations

from typing import Any

from nova.config import Settings

LIMIT_REPLY = (
    "Recibí muchos mensajes seguidos y no alcanzo a atenderlos. "
    "Escríbame de nuevo en unos minutos, por favor."
)


async def check_message_limit(
    conn: Any, settings: Settings, *, tenant_id: str, conversation_id: int
) -> str | None:
    """`None`: puede seguir. Texto: aviso que toca mandar. Vacío: ya se avisó, silencio."""
    windows = (
        (settings.customer_messages_per_minute, 1),
        (settings.customer_messages_per_hour, 60),
    )
    for limit, minutes in windows:
        if limit <= 0:
            continue
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT
                    (SELECT count(*) FROM inbox_messages
                     WHERE tenant_id = %(t)s AND conversation_id = %(c)s
                       AND message_type <> 'reaction'
                       AND created_at > now() - make_interval(mins => %(m)s)) AS received,
                    EXISTS (SELECT 1 FROM outbox_messages
                     WHERE tenant_id = %(t)s AND conversation_id = %(c)s
                       AND payload_json->>'text' = %(reply)s
                       AND created_at > now() - make_interval(mins => %(m)s)) AS warned
                """,
                {"t": tenant_id, "c": conversation_id, "m": minutes, "reply": LIMIT_REPLY},
            )
            row = await cur.fetchone()
        if row and int(row["received"]) > limit:
            return "" if row["warned"] else LIMIT_REPLY
    return None
