"""Componente de memoria: decisiones, preguntas pendientes, cambios de opinión y persistencia."""

from __future__ import annotations

import uuid
from typing import Any

from nova.agente.cerebro import turno_con_herramientas
from nova.config import Settings
from nova.context.memory import LongTermMemoryService
from nova.infra.db import get_db_connection
from nova.memory.rules import cart_decisions, open_question, track_alternatives
from nova.memory.store import load_topic, save_turn
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto

AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")

THREE = {"id": "B3", "nombre": "Bisagra de acero 3 pulgadas", "precio_bs": 15.0, "stock": 9}
FOUR = {"id": "B4", "nombre": "Bisagra de acero 4 pulgadas", "precio_bs": 28.0, "stock": 9}


def _cart(*products: dict[str, Any], entrega: str | None = None) -> dict[str, Any]:
    lines = [{**p, "cantidad": 1} for p in products]
    return {"lineas": lines, "entrega": entrega}


def test_every_change_of_the_cart_is_a_decision() -> None:
    swap = cart_decisions(_cart(FOUR), _cart(THREE))
    assert [(d.field, d.old["id"], d.new["id"]) for d in swap] == [("producto", "B4", "B3")]
    removed = cart_decisions(_cart(FOUR, THREE), _cart(THREE))
    assert [(d.closes, d.new) for d in removed] == [("anulada", None)]
    mode = cart_decisions(_cart(FOUR), _cart(FOUR, entrega="recojo"))
    assert [(d.field, d.new) for d in mode] == [("entrega", {"modo": "recojo"})]
    assert cart_decisions(_cart(FOUR), None, order_created=True) == []


def test_what_is_waiting_for_an_answer() -> None:
    pending = {"disambiguation": {"opciones": [THREE, FOUR]}, "lineas": []}
    assert open_question(pending, None) == ("elegir_opcion", [THREE, FOUR])
    assert open_question(_cart(FOUR), None) == ("entrega", [])
    assert open_question(_cart(FOUR, entrega="recojo"), None) == ("confirmar", [])
    assert open_question(None, None) is None
    assert track_alternatives(pending, _cart(FOUR), {}) == {"B4": [THREE, FOUR]}
    assert track_alternatives(_cart(FOUR), _cart(THREE), {"B4": [THREE, FOUR]}) == {
        "B3": [THREE, FOUR]
    }


async def test_memory_survives_turns_and_changes_of_mind() -> None:
    """Contra PostgreSQL: el carrito, decisiones y eventos persisten entre turnos."""
    tenant = f"mem-{uuid.uuid4().hex[:8]}"
    async with get_db_connection(register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, "+59170000009"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                await cur.execute(
                    "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                    "VALUES (%s, %s, 'c') RETURNING id",
                    (tenant, customer),
                )
                conversation = int(str((await cur.fetchone() or {})["id"]))

            arm = Arm()
            turns = 0

            async def say(text: str, claude: Claude) -> dict[str, Any]:
                nonlocal turns
                turns += 1
                topic = await load_topic(conn, tenant_id=tenant, conversation_id=conversation)
                out = await turno_con_herramientas(
                    gateway=claude,
                    arm=arm,
                    settings=AJUSTES,
                    tenant_id=tenant,
                    resource_id="wa:+59170000009",
                    message_id=f"wamid.mem.{turns}",
                    user_input=text,
                    transcript=[],
                    related_past=[],
                    customer_context="- nombre_cliente: Ana",
                    topic_state=topic.as_state(),
                )
                await save_turn(
                    conn,
                    tenant_id=tenant,
                    customer_id=customer,
                    conversation_id=conversation,
                    before=topic,
                    after=out,
                    source_inbox_id=turns,
                )
                return out

            def names(out: dict[str, Any]) -> list[str]:
                return [ln["nombre"] for ln in (out.get("pending_cart") or {}).get("lineas") or []]

            async def rows(sql: str) -> list[dict[str, Any]]:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (tenant,))
                    return [dict(r) for r in await cur.fetchall()]

            out1 = await say(
                "Quiero la llave de paso para recoger, a nombre de Ana",
                Claude(
                    herramienta(
                        "armar_pedido",
                        items=[{"producto_id": "PL-001", "cantidad": 1}],
                        entrega="recojo",
                        nombre="Ana",
                    )
                ),
            )
            assert names(out1) == ['Llave de paso 1/2"']

            out2 = await say(
                "quita la llave, mejor solo cinta teflón para recoger",
                Claude(
                    herramienta(
                        "armar_pedido",
                        items=[{"producto_id": "PL-005", "cantidad": 1}],
                        entrega="recojo",
                        nombre="Ana",
                    ),
                ),
            )
            assert names(out2) == ["Cinta teflón"]

            decisions = await rows(
                "SELECT new_value->>'id' AS id, status FROM topic_decisions "
                "WHERE tenant_id = %s AND field = 'producto' ORDER BY topic_decisions.id"
            )
            assert [(d["id"], d["status"]) for d in decisions] == [
                ("PL-001", "reemplazada"),
                ("PL-005", "vigente"),
            ]

            await say(
                "sí, confirmo",
                Claude(
                    herramienta("confirmar_pedido"),
                    texto("Listo, su pedido fue registrado."),
                ),
            )
            assert len(arm.creados) == 1
            topics = await rows(
                "SELECT status, waiting FROM conversation_topics WHERE tenant_id = %s"
            )
            assert topics == [{"status": "completado", "waiting": "negocio"}]
            events = await rows("SELECT kind FROM conversation_events WHERE tenant_id = %s")
            assert {"tema_abierto", "decision", "pregunta", "pedido_creado"} <= {
                e["kind"] for e in events
            }

            await say(
                "Quiero 2 llaves de paso para delivery, a nombre de Ana",
                Claude(
                    herramienta(
                        "armar_pedido",
                        items=[{"producto_id": "PL-001", "cantidad": 2}],
                        entrega="delivery",
                        nombre="Ana",
                    )
                ),
            )
            assert len(await rows("SELECT id FROM conversation_topics WHERE tenant_id = %s")) == 2

            await LongTermMemoryService().erase_customer_memory_data(
                conn, tenant_id=tenant, customer_id=customer
            )
            for table in (
                "conversation_topics",
                "topic_decisions",
                "pending_questions",
                "conversation_events",
            ):
                assert not await rows(f"SELECT id FROM {table} WHERE tenant_id = %s"), table
        finally:
            await conn.rollback()
