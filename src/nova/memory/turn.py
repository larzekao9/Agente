"""Las dos entradas de la memoria en un turno: cargar antes del grafo y guardar después."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nova.memory.store import (
    TopicMemory,
    apply_switch,
    load_paused,
    load_topic,
    save_turn,
)
from nova.memory.topics import plan_switch, topic_label


@dataclass
class TurnMemory:
    tenant_id: str
    customer_id: int
    conversation_id: int
    topic: TopicMemory
    # Lo que el agente debe interpretar: sin la frase con la que se pausó.
    text: str
    notice: dict[str, Any] | None = None
    prefix: str = ""


async def load_memory(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    text: str,
    has_image: bool = False,
) -> TurnMemory:
    """Carga el tema con el que sigue la conversación, pausando o retomando si lo pide."""
    topic = await load_topic(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    paused = await load_paused(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    switch = plan_switch("" if has_image else text, topic.data, paused)
    left = topic_label(topic.data) if switch.kind == "pause" else ""
    topic = await apply_switch(
        conn,
        tenant_id=tenant_id,
        customer_id=customer_id,
        conversation_id=conversation_id,
        current=topic,
        switch=switch,
    )
    memory = TurnMemory(tenant_id, customer_id, conversation_id, topic, text)
    if switch.kind == "resume":
        memory.notice = {"kind": "resumed"}
    elif switch.kind == "choose":
        memory.notice = {"kind": "choose", "options": switch.options}
    elif switch.kind == "pause" and switch.rest:
        memory.text = switch.rest
        memory.prefix = f"Dejé en pausa tu pedido de {left}."
    elif switch.kind == "pause":
        memory.notice = {"kind": "paused", "label": left}
    return memory


async def store_memory(
    conn: Any, memory: TurnMemory, after: dict[str, Any], *, source_inbox_id: int | None
) -> str:
    """Guarda lo que dejó el turno y devuelve la respuesta con lo que añade la memoria."""
    await save_turn(
        conn,
        tenant_id=memory.tenant_id,
        customer_id=memory.customer_id,
        conversation_id=memory.conversation_id,
        before=memory.topic,
        after=after,
        source_inbox_id=source_inbox_id,
    )
    reply = str(after.get("reply_text") or "")
    if memory.prefix:
        return f"{memory.prefix}\n\n{reply}"
    if after.get("commerce_action") in {"order_created", "cart_cancelled"}:
        waiting = await load_paused(
            conn, tenant_id=memory.tenant_id, conversation_id=memory.conversation_id
        )
        if waiting:
            labels = "; ".join(topic_label(data) for _, data in waiting)
            reply = f"{reply}\n\nTe queda en pausa: {labels}."
    return reply
