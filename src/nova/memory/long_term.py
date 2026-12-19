"""Lo que se recuerda de un día para otro: resúmenes, cliente que vuelve, olvido y vencimiento.

Los resúmenes los arma el código con datos guardados; el modelo nunca es la fuente de cifras.
"""

from __future__ import annotations

import re
from typing import Any

from nova.context.memory import LongTermMemoryService
from nova.memory.privacy import acquire_customer_privacy_fence
from nova.security.pii import mask_pii

# Horas sin actividad para considerar que el cliente «vuelve».
AWAY_HOURS = 6

_GREETING_RE = re.compile(
    r"(hola+|buenas|buen dia|buenos dias|buenas (tardes|noches)|saludos|que tal)"
    r"([ ,!.]+(que tal|buen dia|buenos dias|buenas( tardes| noches)?|como (estas|esta|va)))?"
    r"[ !.?]*"
)
_REPEAT_RE = re.compile(
    r"\b(lo mismo (de|que) (la otra vez|siempre|antes|la ultima vez|ayer)|lo de siempre|"
    r"repet\w+ (mi|el) (ultimo )?pedido)\b"
)
_ERASE_RE = re.compile(
    r"\b(borr\w+|elimin\w+|olvid\w+)\b.{0,25}\b(mis datos|mi informacion|mi historial|"
    r"todo lo (mio|que (sabes|guardas) de mi))\b"
)
ERASE_PHRASE = "confirmo borrar mis datos"


def is_greeting(text_norm: str) -> bool:
    return bool(_GREETING_RE.fullmatch(text_norm.strip()))


def asks_to_repeat(text_norm: str) -> bool:
    return bool(_REPEAT_RE.search(text_norm))


def asks_to_erase(text_norm: str) -> bool:
    return bool(_ERASE_RE.search(text_norm))


def confirms_erase(text_norm: str) -> bool:
    return text_norm.strip(' .!¡"«»') == ERASE_PHRASE


def answers_erase_question(text_norm: str, last_reply: str) -> str | None:
    """Un «sí» o «no» suelto tras ofrecer el borrado no puede caer en el carrito."""
    if ERASE_PHRASE not in last_reply.lower():
        return None
    said = text_norm.strip(" .!¡")
    if re.fullmatch(r"(si|ok|dale|claro|confirmo)( por favor)?", said):
        return "erase_ask"
    return "erase_no" if re.fullmatch(r"no( gracias)?|mejor no", said) else None


def describe_lines(lines: list[dict[str, Any]]) -> str:
    return ", ".join(f"{ln['cantidad']} × {ln['nombre']}" for ln in lines)


def summarize(
    status: str, cart: dict[str, Any] | None, codes: list[str] | None = None
) -> str | None:
    """Una línea sobre cómo quedó el pedido; `None` si no hay nada que contar."""
    lines = (cart or {}).get("lineas") or []
    if not lines:
        return None
    what = describe_lines(lines)
    if mode := (cart or {}).get("entrega"):
        what = f"{what} ({mode})"
    if status == "completado":
        return f"Pidió {what}. Pedido {', '.join(codes or [])}".strip()
    return f"{'Dejó en pausa' if status == 'en_pausa' else 'Canceló'} {what}"


async def write_summary(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    topic_id: int,
    text: str,
) -> None:
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO conversation_summaries (
                tenant_id, customer_id, conversation_id, topic_id, summary_text
            ) VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, topic_id) WHERE topic_id IS NOT NULL
            DO UPDATE SET summary_text = EXCLUDED.summary_text, created_at = now()
            """,
            (tenant_id, customer_id, conversation_id, topic_id, mask_pii(text)[:2000]),
        )


async def last_order(conn: Any, *, tenant_id: str, customer_id: int) -> dict[str, Any] | None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT e.payload FROM conversation_events e
            JOIN conversations c ON c.id = e.conversation_id
            WHERE e.tenant_id = %s AND c.customer_id = %s AND e.kind = 'pedido_creado'
            ORDER BY e.id DESC LIMIT 1
            """,
            (tenant_id, customer_id),
        )
        row = await cur.fetchone()
    payload = dict(row["payload"] or {}) if row else {}
    return payload if payload.get("lineas") else None


async def welcome_back(conn: Any, *, tenant_id: str, customer_id: int) -> str:
    """Al que vuelve se le recuerda lo que dejó pendiente o lo último que pidió."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT status, data,
                   max(updated_at) OVER () < now() - make_interval(hours => %s) AS away
            FROM conversation_topics
            WHERE tenant_id = %s AND customer_id = %s
            ORDER BY updated_at DESC, id DESC
            """,
            (AWAY_HOURS, tenant_id, customer_id),
        )
        topics = await cur.fetchall()
    if not topics or not topics[0]["away"]:
        return ""
    for topic in topics:
        cart = (topic["data"] or {}).get("pending_cart") or {}
        if topic["status"] in {"activo", "en_pausa"} and cart.get("lineas"):
            return (
                f"La otra vez quedó pendiente: {describe_lines(cart['lineas'])}. "
                "Si quieres seguir, dime «volvamos a» y el producto."
            )
    if order := await last_order(conn, tenant_id=tenant_id, customer_id=customer_id):
        return (
            f"La última vez pediste {describe_lines(order['lineas'])}. "
            "Si quieres lo mismo, dime «lo mismo de la otra vez»."
        )
    return ""


async def forget_customer(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    erase_checkpoints: bool = True,
    locked_conversation_id: int | None = None,
) -> None:
    """Borra lo recordado, los checkpoints asociados y deja de leer los mensajes anteriores."""
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    await LongTermMemoryService().erase_customer_memory_data(
        conn, tenant_id=tenant_id, customer_id=customer_id
    )
    if erase_checkpoints:
        from nova.orchestration.checkpoint_stage import erase_customer_checkpoints

        await erase_customer_checkpoints(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            locked_conversation_id=locked_conversation_id,
        )


_EXPIRED = (
    ("recuerdos", "DELETE FROM customer_memories WHERE expires_at <= now()"),
    ("resumenes", "DELETE FROM conversation_summaries WHERE created_at < {limit}"),
    ("fragmentos", "DELETE FROM conversation_vectors WHERE said_at < {limit}"),
    ("eventos", "DELETE FROM conversation_events WHERE created_at < {limit}"),
    # Las decisiones y preguntas se van con su tema.
    ("temas", "DELETE FROM conversation_topics WHERE updated_at < {limit}"),
)


async def purge_expired(conn: Any, *, keep_days: int) -> dict[str, int]:
    """Borra lo vencido de todos los negocios. Con `keep_days=0` no vence nada."""
    if keep_days <= 0:
        return {}
    limit = f"now() - make_interval(days => {int(keep_days)})"
    deleted: dict[str, int] = {}
    async with conn.cursor() as cur:
        for name, statement in _EXPIRED:
            await cur.execute(statement.format(limit=limit))
            deleted[name] = cur.rowcount
    return deleted
