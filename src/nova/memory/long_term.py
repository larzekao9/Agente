"""Lo que se recuerda de un día para otro: resúmenes, cliente que vuelve, olvido y vencimiento.

Los resúmenes los arma el código con datos guardados; el modelo nunca es la fuente de cifras.
"""

from __future__ import annotations

import re
from typing import Any

from nova.context.memory import LongTermMemoryService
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


async def forget_customer(conn: Any, *, tenant_id: str, customer_id: int) -> None:
    """Borra lo recordado y deja de leer los mensajes anteriores."""
    await LongTermMemoryService().erase_customer_memory_data(
        conn, tenant_id=tenant_id, customer_id=customer_id
    )
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE conversations SET forgotten_before = now() "
            "WHERE tenant_id = %s AND customer_id = %s",
            (tenant_id, customer_id),
        )


async def olvidar_conversacion(
    conn: Any, *, tenant_id: str, conversation_id: int, usuario: str
) -> dict[str, int]:
    """Una persona del equipo borra la memoria de un cliente (p. ej. para volver a probar).

    El agente empieza con él de cero: sin recuerdos, resúmenes, tema ni carrito pendiente, sin
    fragmentos para la búsqueda por sentido y sin leer los mensajes anteriores. Los mensajes NO
    se borran: siguen visibles en la bandeja. Los pedidos viven en el ARM y no se tocan.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT customer_id FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
        )
        fila = await cur.fetchone()
    if fila is None:
        return {"olvidado": 0}
    customer_id = int(fila["customer_id"])
    await LongTermMemoryService().erase_customer_memory_data(
        conn, tenant_id=tenant_id, customer_id=customer_id, requested_by="staff_reset"
    )
    borrados: dict[str, int] = {"olvidado": 1}
    async with conn.cursor() as cur:
        # Los temas se llevan sus decisiones, preguntas y eventos (ON DELETE CASCADE).
        for nombre, tabla in (
            ("temas", "conversation_topics"),
            ("fragmentos", "conversation_vectors"),
        ):
            await cur.execute(
                f"DELETE FROM {tabla} WHERE tenant_id = %s AND customer_id = %s",  # noqa: S608
                (tenant_id, customer_id),
            )
            borrados[nombre] = max(0, int(cur.rowcount or 0))
        await cur.execute(
            "UPDATE conversations SET forgotten_before = now(), updated_at = now() "
            "WHERE tenant_id = %s AND customer_id = %s",
            (tenant_id, customer_id),
        )
        # Estado del cerebro anterior (LangGraph), si existe.
        thread_id = f"{tenant_id}:{conversation_id}"
        for tbl in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            await cur.execute("SELECT to_regclass(%s) AS reg", (f"public.{tbl}",))
            existe = await cur.fetchone()
            if existe and existe.get("reg"):
                await cur.execute(
                    f"DELETE FROM {tbl} WHERE thread_id = %s",  # noqa: S608
                    (thread_id,),
                )
        await cur.execute(
            """
            INSERT INTO audit_logs (
                tenant_id, actor_username, actor_role, action,
                resource_type, resource_id, details_json
            )
            VALUES (%s, %s, 'supervisor', 'memory_erased_by_staff', 'conversation', %s, '{}'::jsonb)
            """,
            (tenant_id, usuario[:120] or "arm_panel", str(conversation_id)),
        )
    return borrados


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
