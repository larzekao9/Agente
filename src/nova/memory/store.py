"""Lectura y escritura de la memoria. Quien llama abre la transacción y la confirma."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from nova.memory.long_term import summarize, write_summary
from nova.memory.privacy import acquire_customer_privacy_fence
from nova.memory.rules import TOPIC_FIELDS, Decision, cart_decisions, open_question
from nova.memory.topics import MAX_PAUSED, Switch, has_something
from nova.security.pii import mask_pii


@dataclass
class TopicMemory:
    topic_id: int | None
    status: str
    data: dict[str, Any]

    def as_state(self) -> dict[str, Any] | None:
        """Lo que el grafo recibe en lugar de su propio recuerdo. `None`: aún no hay tema."""
        if self.topic_id is None:
            return None
        empty: dict[str, Any] = {
            "last_products": [],
            "seen_products": [],
            "saved_interest": [],
            "alternatives": {},
        }
        return {key: self.data.get(key) or empty.get(key) for key in TOPIC_FIELDS}


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, default=str)


async def load_topic(conn: Any, *, tenant_id: str, conversation_id: int) -> TopicMemory:
    """El tema activo de la conversación y, si no hay, el último que se cerró.

    Uno en pausa nunca se carga solo: hay que retomarlo.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, status, data FROM conversation_topics
            WHERE tenant_id = %s AND conversation_id = %s AND status <> 'en_pausa'
            ORDER BY (status = 'activo') DESC, updated_at DESC, id DESC
            LIMIT 1
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    if row is None:
        return TopicMemory(None, "", {})
    return TopicMemory(int(row["id"]), str(row["status"]), dict(row["data"] or {}))


async def load_paused(
    conn: Any, *, tenant_id: str, conversation_id: int
) -> list[tuple[int, dict[str, Any]]]:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id, data FROM conversation_topics "
            "WHERE tenant_id = %s AND conversation_id = %s AND status = 'en_pausa' ORDER BY id",
            (tenant_id, conversation_id),
        )
        rows = await cur.fetchall()
    return [(int(row["id"]), dict(row["data"] or {})) for row in rows]


async def apply_switch(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    current: TopicMemory,
    switch: Switch,
) -> TopicMemory:
    """Pausa o retoma y devuelve el tema con el que sigue la conversación."""
    if switch.kind not in {"pause", "resume"}:
        return current
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    events: list[tuple[int, str]] = []
    if current.status == "activo" and current.topic_id is not None:
        # Uno vacío no merece quedar esperando.
        status = "en_pausa" if has_something(current.data) else "cancelado"
        await _set_status(conn, tenant_id, current.topic_id, status)
        if status == "en_pausa":
            events.append((current.topic_id, "tema_pausado"))
            if text := summarize("en_pausa", current.data.get("pending_cart")):
                await write_summary(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    conversation_id=conversation_id,
                    topic_id=current.topic_id,
                    text=text,
                )
    seen = {key: current.data.get(key) for key in ("last_products", "seen_products")}

    if switch.kind == "pause":
        topic_id = await _open_topic(conn, tenant_id, customer_id, conversation_id)
        data: dict[str, Any] = seen
        events.append((topic_id, "tema_abierto"))
        waiting = await load_paused(conn, tenant_id=tenant_id, conversation_id=conversation_id)
        for old_id, _ in waiting[:-MAX_PAUSED]:
            await _set_status(conn, tenant_id, old_id, "cancelado")
            events.append((old_id, "tema_cancelado"))
    else:
        assert switch.target is not None
        topic_id = switch.target
        await _set_status(conn, tenant_id, topic_id, "activo")
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT data FROM conversation_topics WHERE tenant_id = %s AND id = %s",
                (tenant_id, topic_id),
            )
            row = await cur.fetchone()
        data = dict(row["data"] or {})
        data["topic_choices"] = None
        events.append((topic_id, "tema_retomado"))

    for event_topic, kind in events:
        await _add_event(conn, tenant_id, conversation_id, event_topic, kind, {})
    return TopicMemory(topic_id, "activo", data)


async def record_arm_notice(
    conn: Any, *, tenant_id: str, conversation_id: int, kind: str, order_code: str | None
) -> None:
    """Un aviso del ARM (pago, envío, cancelación) actualiza el tema que originó el pedido."""
    customer_id = await _conversation_customer_id(conn, tenant_id, conversation_id)
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    topic_id = None
    if order_code:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT topic_id FROM conversation_events "
                "WHERE tenant_id = %s AND conversation_id = %s AND kind = 'pedido_creado' "
                "AND payload->'codigos' ? %s ORDER BY id DESC LIMIT 1",
                (tenant_id, conversation_id, order_code),
            )
            row = await cur.fetchone()
        topic_id = int(row["topic_id"]) if row and row["topic_id"] is not None else None
    if topic_id is not None:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE conversation_topics SET waiting = 'nada', version = version + 1, "
                "status = CASE WHEN %s THEN 'cancelado' ELSE status END, updated_at = now() "
                "WHERE tenant_id = %s AND id = %s",
                (kind == "pedido_cancelado", tenant_id, topic_id),
            )
    await _add_event(
        conn,
        tenant_id,
        conversation_id,
        topic_id,
        "aviso_arm",
        {"tipo": kind, "pedido": order_code},
    )


async def _set_status(conn: Any, tenant_id: str, topic_id: int, status: str) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE conversation_topics SET status = %s, version = version + 1, "
            "updated_at = now() WHERE tenant_id = %s AND id = %s",
            (status, tenant_id, topic_id),
        )


async def record_clarification(conn: Any, tenant_id: str, conversation_id: int) -> None:
    """Había más de un pedido en pausa y se preguntó cuál."""
    await _add_event(conn, tenant_id, conversation_id, None, "aclaracion_tema", {})


async def record_rate_limit(conn: Any, tenant_id: str, conversation_id: int) -> None:
    """El cliente mandó más de lo que se atiende y se le avisó."""
    await _add_event(conn, tenant_id, conversation_id, None, "limite_mensajes", {})


async def _add_event(
    conn: Any,
    tenant_id: str,
    conversation_id: int,
    topic_id: int | None,
    kind: str,
    payload: dict[str, Any],
) -> None:
    customer_id = await _conversation_customer_id(conn, tenant_id, conversation_id)
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO conversation_events "
            "(tenant_id, conversation_id, topic_id, kind, payload) "
            "VALUES (%s, %s, %s, %s, %s::jsonb)",
            (tenant_id, conversation_id, topic_id, kind, mask_pii(_json(payload) or "{}")),
        )


async def save_turn(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    before: TopicMemory,
    after: dict[str, Any],
    source_inbox_id: int | None,
) -> int | None:
    """Registra lo que dejó el turno: tema, decisiones, pregunta pendiente y eventos."""
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    cart = after.get("pending_cart")
    pending_action = after.get("pending_action")
    action = str(after.get("commerce_action") or "")
    order_created = action == "order_created"
    cancelled = action == "cart_cancelled"
    handoff = bool(after.get("handoff_requested"))
    data = {key: after.get(key) for key in TOPIC_FIELDS}
    events: list[tuple[str, dict[str, Any]]] = []

    topic_id = before.topic_id
    closed = before.status in {"completado", "cancelado"}
    something_to_continue = bool(cart or pending_action) or order_created
    if (topic_id is None or closed) and something_to_continue:
        topic_id = await _open_topic(conn, tenant_id, customer_id, conversation_id)
        events.append(("tema_abierto", {}))
        previous: dict[str, Any] = {}
    else:
        previous = before.data

    if topic_id is not None:
        for decision in cart_decisions(
            previous.get("pending_cart"), cart, order_created=order_created
        ):
            await _record_decision(conn, tenant_id, topic_id, decision, source_inbox_id)
            events.append(
                (
                    "decision",
                    {"campo": decision.field, "antes": decision.old, "ahora": decision.new},
                )
            )
        if cancelled:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE topic_decisions SET status = 'anulada' "
                    "WHERE tenant_id = %s AND topic_id = %s AND status = 'vigente'",
                    (tenant_id, topic_id),
                )
        events += await _sync_question(
            conn, tenant_id, topic_id, open_question(cart, pending_action)
        )

    # Lo que había en el carrito antes de este turno: es lo que se pidió o se canceló.
    ordered = previous.get("pending_cart") or {}
    codes = [str(code) for code in after.get("authorized_order_codes") or []]
    if order_created:
        events.append(
            (
                "pedido_creado",
                {
                    "codigos": codes,
                    "lineas": [
                        {k: ln[k] for k in ("id", "nombre", "cantidad")}
                        for ln in ordered.get("lineas") or []
                    ],
                    "entrega": ordered.get("entrega"),
                },
            )
        )
    if handoff:
        events.append(("pase_a_persona", {"motivo": str(after.get("route_reason") or "")}))
    for call in after.get("arm_calls") or []:
        events.append(("consulta_arm", {"operacion": str(call)}))

    if topic_id is not None:
        status = "completado" if order_created else "cancelado" if cancelled else "activo"
        if status == "activo" and closed and not something_to_continue:
            status = before.status
        waiting = (
            "negocio"
            if handoff or order_created
            else "cliente"
            if status == "activo" and open_question(cart, pending_action)
            else "nada"
        )
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE conversation_topics
                SET data = %s::jsonb, status = %s, waiting = %s,
                    version = version + 1, updated_at = now()
                WHERE tenant_id = %s AND id = %s
                """,
                (_json(data), status, waiting, tenant_id, topic_id),
            )
        if status != "activo" and status != before.status:
            events.append((f"tema_{status}", {}))
            if text := summarize(status, ordered, codes):
                await write_summary(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    conversation_id=conversation_id,
                    topic_id=topic_id,
                    text=text,
                )

    for kind, payload in events:
        await _add_event(conn, tenant_id, conversation_id, topic_id, kind, payload)
    return topic_id


async def _open_topic(conn: Any, tenant_id: str, customer_id: int, conversation_id: int) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO conversation_topics (tenant_id, customer_id, conversation_id) "
            "VALUES (%s, %s, %s) RETURNING id",
            (tenant_id, customer_id, conversation_id),
        )
        row = await cur.fetchone()
    assert row is not None
    return int(row["id"])


async def _conversation_customer_id(conn: Any, tenant_id: str, conversation_id: int) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT customer_id FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError("Conversation not found")
    return int(row["customer_id"])


async def _record_decision(
    conn: Any, tenant_id: str, topic_id: int, decision: Decision, source_inbox_id: int | None
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE topic_decisions SET status = %s "
            "WHERE tenant_id = %s AND topic_id = %s AND field = %s AND item_id = %s "
            "AND status = 'vigente'",
            (
                decision.closes,
                tenant_id,
                topic_id,
                decision.field,
                decision.closes_item or decision.item_id,
            ),
        )
        # Quitar no deja nada vigente: solo queda anulada la anterior.
        await cur.execute(
            "INSERT INTO topic_decisions "
            "(tenant_id, topic_id, field, item_id, old_value, new_value, status, source_inbox_id) "
            "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)",
            (
                tenant_id,
                topic_id,
                decision.field,
                decision.item_id,
                _json(decision.old),
                _json(decision.new),
                "vigente" if decision.new is not None else "anulada",
                source_inbox_id,
            ),
        )


async def _sync_question(
    conn: Any,
    tenant_id: str,
    topic_id: int,
    question: tuple[str, list[dict[str, Any]]] | None,
) -> list[tuple[str, dict[str, Any]]]:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id, kind, options FROM pending_questions "
            "WHERE tenant_id = %s AND topic_id = %s AND status = 'abierta'",
            (tenant_id, topic_id),
        )
        current = await cur.fetchone()
    ids = [str(o.get("id") or "") for o in question[1]] if question else []
    if current is not None:
        same_ids = ids == [str(o.get("id") or "") for o in current["options"] or []]
        if question and current["kind"] == question[0] and same_ids:
            return []
    events: list[tuple[str, dict[str, Any]]] = []
    async with conn.cursor() as cur:
        if current is not None:
            closed = (
                "respondida"
                if question is None or question[0] != current["kind"]
                else ("reemplazada")
            )
            await cur.execute(
                "UPDATE pending_questions SET status = %s, closed_at = now() "
                "WHERE tenant_id = %s AND id = %s",
                (closed, tenant_id, current["id"]),
            )
            events.append(("respuesta", {"pregunta": current["kind"], "estado": closed}))
        if question is not None:
            await cur.execute(
                "INSERT INTO pending_questions (tenant_id, topic_id, kind, options) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (tenant_id, topic_id, question[0], _json(question[1])),
            )
            events.append(("pregunta", {"tipo": question[0]}))
    return events
