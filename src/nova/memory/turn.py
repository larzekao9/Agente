"""Las dos entradas de la memoria en un turno: cargar antes del grafo y guardar después."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nova.execution.commerce_flow import normalize
from nova.memory.long_term import (
    answers_erase_question,
    asks_to_erase,
    asks_to_repeat,
    confirms_erase,
    forget_customer,
    is_greeting,
    last_order,
    welcome_back,
)
from nova.memory.store import (
    TopicMemory,
    apply_switch,
    load_paused,
    load_topic,
    record_clarification,
    save_turn,
)
from nova.memory.topics import Switch, has_something, plan_switch, topic_label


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
    suffix: str = ""
    # El cliente acaba de borrar sus datos: nada de lo anterior entra en este turno.
    forget: bool = False
    # Mutaciones diferidas para la publicación atómica (Stage 4 del runtime por etapas).
    original_topic: TopicMemory | None = None
    switch: Switch | None = None
    clarify: bool = False
    pending_forget: bool = False


async def _load_memory_impl(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    text: str,
    has_image: bool = False,
    last_reply: str = "",
    apply_mutations: bool = True,
) -> TurnMemory:
    said = "" if has_image else normalize(text)
    if confirms_erase(said):
        if apply_mutations:
            await forget_customer(conn, tenant_id=tenant_id, customer_id=customer_id)
        empty = TopicMemory(None, "", {})
        return TurnMemory(
            tenant_id,
            customer_id,
            conversation_id,
            empty,
            text,
            notice={"kind": "erased"},
            forget=True,
            pending_forget=not apply_mutations,
        )
    topic = await load_topic(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    paused = await load_paused(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    switch = plan_switch("" if has_image else text, topic.data, paused)
    left = topic_label(topic.data) if switch.kind == "pause" else ""
    original_topic = topic
    pending_switch: Switch | None = None
    if apply_mutations:
        topic = await apply_switch(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            conversation_id=conversation_id,
            current=topic,
            switch=switch,
        )
    elif switch.kind == "pause":
        pending_switch = switch
        seen = {key: topic.data.get(key) for key in ("last_products", "seen_products")}
        topic = TopicMemory(None, "activo", seen)
    elif switch.kind == "resume" and switch.target is not None:
        pending_switch = switch
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT data FROM conversation_topics WHERE tenant_id = %s AND id = %s",
                (tenant_id, switch.target),
            )
            row = await cur.fetchone()
        data = dict(row["data"] or {}) if row else {}
        data["topic_choices"] = None
        topic = TopicMemory(switch.target, "activo", data)

    memory = TurnMemory(
        tenant_id,
        customer_id,
        conversation_id,
        topic,
        text,
        original_topic=original_topic if pending_switch is not None else None,
        switch=pending_switch,
    )
    if answer := answers_erase_question(said, last_reply):
        memory.notice = {"kind": answer}
    elif asks_to_erase(said):
        memory.notice = {"kind": "erase_ask"}
    elif (
        asks_to_repeat(said)
        and not has_something(topic.data)
        and (order := await last_order(conn, tenant_id=tenant_id, customer_id=customer_id))
    ):
        memory.notice = {"kind": "repeat", **order}
    elif is_greeting(said):
        memory.suffix = await welcome_back(conn, tenant_id=tenant_id, customer_id=customer_id)
    elif switch.kind == "resume":
        memory.notice = {"kind": "resumed"}
    elif switch.kind == "choose":
        if apply_mutations:
            await record_clarification(conn, tenant_id, conversation_id)
        else:
            memory.clarify = True
        memory.notice = {"kind": "choose", "options": switch.options}
    elif switch.kind == "pause" and switch.rest:
        memory.text = switch.rest
        memory.prefix = f"Dejé en pausa tu pedido de {left}."
    elif switch.kind == "pause":
        memory.notice = {"kind": "paused", "label": left}
    return memory


async def load_memory(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    text: str,
    has_image: bool = False,
    last_reply: str = "",
) -> TurnMemory:
    """Carga el tema con el que sigue la conversación, pausando o retomando si lo pide."""
    return await _load_memory_impl(
        conn,
        tenant_id=tenant_id,
        customer_id=customer_id,
        conversation_id=conversation_id,
        text=text,
        has_image=has_image,
        last_reply=last_reply,
        apply_mutations=True,
    )


async def prepare_memory(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    conversation_id: int,
    text: str,
    has_image: bool = False,
    last_reply: str = "",
) -> TurnMemory:
    """Versión de solo lectura para Stage 2: las mutaciones se aplican al publicar en Stage 4."""
    return await _load_memory_impl(
        conn,
        tenant_id=tenant_id,
        customer_id=customer_id,
        conversation_id=conversation_id,
        text=text,
        has_image=has_image,
        last_reply=last_reply,
        apply_mutations=False,
    )


async def store_memory(
    conn: Any, memory: TurnMemory, after: dict[str, Any], *, source_inbox_id: int | None
) -> str:
    """Guarda lo que dejó el turno y devuelve la respuesta con lo que añade la memoria."""
    if memory.pending_forget:
        await forget_customer(
            conn,
            tenant_id=memory.tenant_id,
            customer_id=memory.customer_id,
            locked_conversation_id=memory.conversation_id,
        )
        return str(after.get("reply_text") or "")
    before = memory.topic
    if memory.switch is not None:
        before = await apply_switch(
            conn,
            tenant_id=memory.tenant_id,
            customer_id=memory.customer_id,
            conversation_id=memory.conversation_id,
            current=memory.original_topic or memory.topic,
            switch=memory.switch,
        )
    if memory.clarify:
        await record_clarification(conn, memory.tenant_id, memory.conversation_id)
    await save_turn(
        conn,
        tenant_id=memory.tenant_id,
        customer_id=memory.customer_id,
        conversation_id=memory.conversation_id,
        before=before,
        after=after,
        source_inbox_id=source_inbox_id,
    )
    reply = str(after.get("reply_text") or "")
    if memory.suffix:
        return f"{reply}\n\n{memory.suffix}"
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
