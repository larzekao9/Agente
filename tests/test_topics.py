"""Varios temas en una conversación: pausar, retomar, preguntar y avisos del ARM."""

from __future__ import annotations

import uuid
from typing import Any

from nova.agente.cerebro import turno_con_herramientas
from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.memory.store import record_arm_notice
from nova.memory.topics import plan_switch
from nova.memory.turn import load_memory, store_memory
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto

AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")


def _data(*names: str) -> dict[str, Any]:
    return {"pending_cart": {"lineas": [{"id": n, "nombre": n, "cantidad": 1} for n in names]}}


def test_only_a_clear_request_opens_another_order() -> None:
    current = _data("Candado 50 mm")
    for said in ("dejemos eso para después", "guarda ese pedido en pausa", "antes de eso"):
        assert plan_switch(said, current, []).kind == "pause", said
    switch = plan_switch("por separado quiero 2 martillos", current, [])
    assert (switch.kind, switch.rest) == ("pause", "quiero 2 martillos")
    for said in (
        "aparte de eso quiero una pintura",
        "quiero tambien un martillo",
        "te pago mas tarde",
        "donde esta mi otro pedido?",
    ):
        assert plan_switch(said, current, []).kind == "none", said
    assert plan_switch("dejemos eso para después", {}, []).kind == "none"


def test_coming_back_asks_when_there_are_two_candidates() -> None:
    paused = [(1, _data("Candado 50 mm")), (2, _data("Pintura azul"))]
    assert plan_switch("volvamos al candado", {}, paused).target == 1
    assert plan_switch("retomemos la pintura", _data("Martillo"), paused).target == 2
    asked = plan_switch("volvamos a lo de antes", _data("Martillo"), paused)
    assert asked.kind == "choose" and [o["id"] for o in asked.options] == [1, 2]
    for said in ("el 2", "el de la pintura"):
        assert plan_switch(said, {"topic_choices": asked.options}, paused).target == 2, said
    # Si lo que nombra está en el pedido en curso, no se cambia de tema.
    assert plan_switch("sigamos con el martillo", _data("Martillo"), paused).kind == "none"
    assert plan_switch("sigamos con eso", _data("Martillo"), paused).kind == "none"


async def test_two_orders_are_kept_apart_and_resumed() -> None:
    tenant = f"top-{uuid.uuid4().hex[:8]}"
    async with get_db_connection(register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, "+59170000008"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                await cur.execute(
                    "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                    "VALUES (%s, %s, 't') RETURNING id",
                    (tenant, customer),
                )
                conversation = int(str((await cur.fetchone() or {})["id"]))

            arm = Arm()
            turns = 0

            async def say(text: str, claude: Claude) -> tuple[str, list[str]]:
                nonlocal turns
                turns += 1
                memory = await load_memory(
                    conn,
                    tenant_id=tenant,
                    customer_id=customer,
                    conversation_id=conversation,
                    text=text,
                )
                out = await turno_con_herramientas(
                    gateway=claude,
                    arm=arm,
                    settings=AJUSTES,
                    tenant_id=tenant,
                    resource_id="wa:+59170000008",
                    message_id=f"wamid.top.{turns}",
                    user_input=memory.text,
                    transcript=[],
                    related_past=[],
                    customer_context="",
                    topic_state=memory.topic.as_state(),
                    aviso_memoria=memory.notice,
                )
                reply = await store_memory(conn, memory, out, source_inbox_id=turns)
                cart = out.get("pending_cart") or {}
                return reply, [ln["nombre"] for ln in cart.get("lineas") or []]

            _, first = await say(
                "Quiero 2 llaves de paso para recoger, a nombre de Ana",
                Claude(
                    herramienta(
                        "armar_pedido",
                        items=[{"producto_id": "PL-001", "cantidad": 2}],
                        entrega="recojo",
                        nombre="Ana",
                    )
                ),
            )
            assert first == ['Llave de paso 1/2"']

            reply, cart = await say(
                "por separado quiero cinta teflón para recoger, a nombre de Ana",
                Claude(
                    herramienta(
                        "armar_pedido",
                        items=[{"producto_id": "PL-005", "cantidad": 1}],
                        entrega="recojo",
                        nombre="Ana",
                    )
                ),
            )
            assert reply.startswith("Dejé en pausa tu pedido de")
            assert cart == ["Cinta teflón"]

            _, cart = await say("a que hora atienden?", Claude(texto("Atendemos de 8 a 18.")))
            assert cart == ["Cinta teflón"]

            reply, _ = await say(
                "sí, confirmo",
                Claude(
                    herramienta("confirmar_pedido"),
                    texto("Listo, su pedido quedó registrado."),
                ),
            )
            assert "Te queda en pausa" in reply and len(arm.creados) == 1

            async def one(sql: str) -> dict[str, Any]:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (tenant,))
                    return dict(await cur.fetchone() or {})

            code = (
                await one(
                    "SELECT payload->'codigos'->>0 AS code FROM conversation_events "
                    "WHERE tenant_id = %s AND kind = 'pedido_creado'"
                )
            )["code"]
            assert code == "P-0100"
            await record_arm_notice(
                conn,
                tenant_id=tenant,
                conversation_id=conversation,
                kind="pedido_cancelado",
                order_code=str(code),
            )
            cancelled = await one(
                "SELECT t.status, t.waiting FROM conversation_events e "
                "JOIN conversation_topics t ON t.id = e.topic_id "
                "WHERE e.tenant_id = %s AND e.kind = 'aviso_arm'"
            )
            assert cancelled == {"status": "cancelado", "waiting": "nada"}

            c_resume = Claude(texto("Retomamos su pedido de llave de paso."))
            _, cart = await say("volvamos a la llave de paso", c_resume)
            assert cart == first
            assert "retomar el pedido" in c_resume.sistema
        finally:
            await conn.rollback()
