"""Lo que se recuerda de un día para otro: resúmenes, regreso, repetir, borrar y vencer."""

from __future__ import annotations

import uuid
from typing import Any

from nova.agente.cerebro import turno_con_herramientas
from nova.config import Settings
from nova.context.transcript import load_transcript
from nova.infra.db import get_db_connection
from nova.memory.long_term import (
    ERASE_PHRASE,
    answers_erase_question,
    asks_to_erase,
    asks_to_repeat,
    confirms_erase,
    is_greeting,
    purge_expired,
)
from nova.memory.metrics import memory_metrics
from nova.memory.turn import load_memory, store_memory
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto

AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")


def test_what_counts_as_greeting_repeat_and_erase() -> None:
    assert is_greeting("hola") and is_greeting("buenas tardes, que tal?")
    assert not is_greeting("hola, tienen candados?")
    assert asks_to_repeat("quiero lo mismo de la otra vez") and asks_to_repeat("lo de siempre")
    assert not asks_to_repeat("es lo mismo que la de 3?")
    assert asks_to_erase("quiero que borren mis datos")
    assert not asks_to_erase("borra la pintura del pedido")
    assert confirms_erase("confirmo borrar mis datos.")
    assert not confirms_erase("confirmo")


async def test_a_returning_customer_is_remembered_until_they_ask_to_be_forgotten() -> None:
    tenant = f"lt-{uuid.uuid4().hex[:8]}"
    async with get_db_connection(register_pgvector=False) as conn:
        try:

            async def one(sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
                async with conn.cursor() as cur:
                    await cur.execute(sql, params)
                    return dict(await cur.fetchone() or {})

            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
            customer = int(
                (
                    await one(
                        "INSERT INTO customers (tenant_id, phone_number) "
                        "VALUES (%s, %s) RETURNING id",
                        (tenant, "+59170000007"),
                    )
                )["id"]
            )
            conversation = int(
                (
                    await one(
                        "INSERT INTO conversations "
                        "(tenant_id, customer_id, external_conversation_id) "
                        "VALUES (%s, %s, 'l') RETURNING id",
                        (tenant, customer),
                    )
                )["id"]
            )
            arm = Arm()
            turns = 0

            async def say(text: str, claude: Claude) -> tuple[str, dict[str, Any]]:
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
                    resource_id="wa:+59170000007",
                    message_id=f"wamid.lt.{turns}",
                    user_input=memory.text,
                    transcript=[],
                    related_past=[],
                    customer_context="",
                    topic_state=memory.topic.as_state(),
                    aviso_memoria=memory.notice,
                )
                return await store_memory(conn, memory, out, source_inbox_id=turns), out

            await say(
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
            await say(
                "sí, confirmo",
                Claude(
                    herramienta("confirmar_pedido"),
                    texto("Listo, su pedido fue registrado."),
                ),
            )
            summary = await one(
                "SELECT summary_text FROM conversation_summaries WHERE tenant_id = %s", (tenant,)
            )
            assert "2 × Llave de paso" in summary["summary_text"]
            assert "(recojo). Pedido P-0100" in summary["summary_text"]

            reply, _ = await say("hola", Claude(texto("¡Hola! ¿En qué le ayudo?")))
            assert "La última vez" not in reply  # acaba de hablar: no «vuelve»
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE conversation_topics SET updated_at = now() - interval '1 day' "
                    "WHERE tenant_id = %s",
                    (tenant,),
                )
            reply, _ = await say("hola", Claude(texto("¡Hola! ¿En qué le ayudo?")))
            assert "La última vez pediste 2 × Llave de paso" in reply

            c_repeat = Claude(texto("Con gusto, verifico disponibilidad para repetir su pedido."))
            await say("quiero lo mismo de la otra vez", c_repeat)
            assert "2 × Llave de paso" in c_repeat.sistema

            c_ask = Claude()
            reply, _ = await say("borra mis datos", c_ask)
            assert c_ask.vueltas == 0
            assert ERASE_PHRASE in reply

            c_erase = Claude()
            reply, out = await say("confirmo borrar mis datos", c_erase)
            assert c_erase.vueltas == 0
            assert "borré" in reply and not out.get("pending_cart")
            for table in ("conversation_topics", "conversation_summaries", "customer_memories"):
                count = await one(
                    f"SELECT count(*) AS n FROM {table} WHERE tenant_id = %s", (tenant,)
                )
                assert count["n"] == 0, table
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO inbox_messages (tenant_id, conversation_id, customer_id, "
                    "message_type, text_body, idempotency_key, external_message_id, created_at, "
                    "raw_payload, received_at) "
                    "VALUES (%s, %s, %s, 'text', 'algo de antes', %s, %s, "
                    "now() - interval '1 minute', '{}', now())",
                    (tenant, conversation, customer, tenant, tenant),
                )
            assert not await load_transcript(
                conn, tenant_id=tenant, conversation_db_id=conversation, exclude_inbox_ids=[]
            )
        finally:
            await conn.rollback()


async def test_old_memory_expires() -> None:
    tenant = f"ex-{uuid.uuid4().hex[:8]}"
    async with get_db_connection(register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, "+59170000006"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                for age, text in ((100, "viejo"), (5, "nuevo")):
                    await cur.execute(
                        "INSERT INTO conversation_summaries "
                        "(tenant_id, customer_id, summary_text, created_at) "
                        "VALUES (%s, %s, %s, now() - make_interval(days => %s))",
                        (tenant, customer, text, age),
                    )
            assert await purge_expired(conn, keep_days=0) == {}
            await purge_expired(conn, keep_days=90)
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT summary_text FROM conversation_summaries WHERE tenant_id = %s",
                    (tenant,),
                )
                assert [r["summary_text"] for r in await cur.fetchall()] == ["nuevo"]
        finally:
            await conn.rollback()


def test_a_bare_yes_after_offering_to_erase_does_not_reach_the_cart() -> None:
    offer = f"Puedo borrar lo que recuerdo de ti. Para confirmar, escribe: {ERASE_PHRASE}"
    assert answers_erase_question("si", offer) == "erase_ask"
    assert answers_erase_question("no", offer) == "erase_no"
    assert answers_erase_question("si", "¿Confirma el pedido?") is None


async def test_memory_metrics_count_what_was_saved() -> None:
    tenant = f"mm-{uuid.uuid4().hex[:8]}"
    async with get_db_connection(register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, "+59170000005"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                await cur.execute(
                    "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                    "VALUES (%s, %s, 'm') RETURNING id",
                    (tenant, customer),
                )
                conversation = int(str((await cur.fetchone() or {})["id"]))
                for kind in ("tema_abierto", "tema_retomado", "aclaracion_tema"):
                    await cur.execute(
                        "INSERT INTO conversation_events (tenant_id, conversation_id, kind) "
                        "VALUES (%s, %s, %s)",
                        (tenant, conversation, kind),
                    )
            figures = await memory_metrics(conn, tenant_id=tenant)
            assert figures["temas_abiertos"] == figures["temas_retomados"] == 1
            assert figures["aclaraciones_pedidas"] == 1
            assert figures["preguntas_repetidas"] == figures["borrados_a_pedido"] == 0
        finally:
            await conn.rollback()
