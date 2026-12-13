"""Lectura y escritura de la memoria. Quien llama abre la transacción y la confirma."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from nova.memory.rules import TOPIC_FIELDS, Decision, cart_decisions, open_question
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
    """El tema activo de la conversación y, si no hay, el último que se cerró."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, status, data FROM conversation_topics
            WHERE tenant_id = %s AND conversation_id = %s
            ORDER BY (status = 'activo') DESC, id DESC
            LIMIT 1
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    if row is None:
        return TopicMemory(None, "", {})
    return TopicMemory(int(row["id"]), str(row["status"]), dict(row["data"] or {}))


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

    if order_created:
        events.append(("pedido_creado", {"codigos": after.get("authorized_order_codes") or []}))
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
            if handoff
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

    for kind, payload in events:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO conversation_events "
                "(tenant_id, conversation_id, topic_id, kind, payload) "
                "VALUES (%s, %s, %s, %s, %s::jsonb)",
                (tenant_id, conversation_id, topic_id, kind, mask_pii(_json(payload) or "{}")),
            )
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
