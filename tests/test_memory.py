"""Componente de memoria: decisiones, preguntas pendientes, cambios de opinión y persistencia."""

from __future__ import annotations

import uuid
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from nova.context.memory import LongTermMemoryService
from nova.infra.db import get_db_connection
from nova.memory.revision import find_revision
from nova.memory.rules import cart_decisions, open_question, track_alternatives
from nova.memory.store import load_topic, save_turn
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from tests.test_commerce_flow import FakeArm, StubGateway

THREE = {"id": "B3", "nombre": "Bisagra de acero 3 pulgadas", "precio_bs": 15.0, "stock": 9}
FOUR = {"id": "B4", "nombre": "Bisagra de acero 4 pulgadas", "precio_bs": 28.0, "stock": 9}


def _cart(*products: dict[str, Any], entrega: str | None = None) -> dict[str, Any]:
    lines = [{**p, "cantidad": 1} for p in products]
    return {"lineas": lines, "entrega": entrega}


def test_going_back_to_the_option_left_behind() -> None:
    alternatives = {"B4": [THREE, FOUR]}
    for said in ("no, finalmente la de 3", "mejor la de 3", "cambia a la de 3", "mejor la otra"):
        found = find_revision(said, _cart(FOUR), alternatives=alternatives)
        assert found is not None and found[0] == "B4" and found[1]["id"] == "B3", said
    # Sin las opciones guardadas, vale lo que se le mostró del mismo tipo.
    assert find_revision("mejor la de 3", _cart(FOUR), seen=[THREE, FOUR]) is not None


def test_these_are_not_changes_of_mind() -> None:
    alternatives = {"B4": [THREE, FOUR]}
    for said in (
        "agrega la de 3",
        "mejor que sean 3",
        "la de 3 cuanto vale?",
        "no, gracias",
        "mejor mañana paso",
        "finalmente la de 4",
    ):
        assert find_revision(said, _cart(FOUR), alternatives=alternatives) is None, said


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
    """Contra PostgreSQL: lo que se carga es lo que se guardó, sin el recuerdo del grafo."""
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

            arm = FakeArm()
            turns = 0

            async def say(text: str) -> dict[str, Any]:
                nonlocal turns
                turns += 1
                # Un grafo nuevo en cada turno: solo la tabla recuerda.
                graph = build_nova_graph(
                    gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm
                )
                topic = await load_topic(conn, tenant_id=tenant, conversation_id=conversation)
                out = await run_agent_turn(
                    graph,
                    tenant_id=tenant,
                    conversation_id=conversation,
                    customer_id=customer,
                    user_input=text,
                    resource_id="wa:+59170000009",
                    message_id=f"wamid.mem.{turns}",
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

            await say("Quiero 1 pintura")
            asked = await rows(
                "SELECT kind FROM pending_questions WHERE tenant_id = %s AND status = 'abierta'"
            )
            assert [q["kind"] for q in asked] == ["elegir_opcion"]

            assert names(await say("la azul")) == ["Pintura azul 1 galón"]
            out = await say("no, mejor la blanca")
            assert names(out) == ["Pintura blanca 1 galón"]
            assert "Cambié" in out["reply_text"]
            assert names(await say("no, finalmente la azul")) == ["Pintura azul 1 galón"]

            decisions = await rows(
                "SELECT new_value->>'id' AS id, status FROM topic_decisions "
                "WHERE tenant_id = %s AND field = 'producto' ORDER BY topic_decisions.id"
            )
            assert [(d["id"], d["status"]) for d in decisions] == [
                ("PINT-02", "reemplazada"),
                ("PINT-01", "reemplazada"),
                ("PINT-02", "vigente"),
            ]

            await say("lo recojo en tienda")
            await say("sí, confirmo")
            assert len(arm.orders) == 1
            topics = await rows(
                "SELECT status, waiting FROM conversation_topics WHERE tenant_id = %s"
            )
            assert topics == [{"status": "completado", "waiting": "negocio"}]
            events = await rows("SELECT kind FROM conversation_events WHERE tenant_id = %s")
            assert {"tema_abierto", "decision", "pregunta", "pedido_creado"} <= {
                e["kind"] for e in events
            }

            await say("Quiero 2 martillos")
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
