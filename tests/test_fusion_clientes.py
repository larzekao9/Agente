"""Pruebas de fusión de clientes con dos fichas y concurrencia en entrada (Punto 3)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from nova.channel import repository
from nova.channel.entrada import guardar_entrantes
from nova.channel.models import CustomerIdentity, NormalizedMessage
from nova.infra.db import get_db_connection
from nova.orchestration import turn_service
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from tests.apoyo_fusion import AJUSTES, IA, ArmFisico, Kapso
from tests.test_agente_herramientas import texto

pytestmark = pytest.mark.integration


def _msg(
    *,
    tenant_id: str,
    chat_id: str,
    phone: str | None = None,
    bsuid: str | None = None,
    name: str | None = None,
    text: str = "hola",
) -> NormalizedMessage:
    ext_id = f"wamid.{uuid.uuid4().hex}"
    return NormalizedMessage(
        tenant_id=tenant_id,
        channel="whatsapp",
        external_message_id=ext_id,
        idempotency_key=f"wa:{ext_id}",
        conversation_id=chat_id,
        identity=CustomerIdentity(
            phone_number=phone,
            business_scoped_user_id=bsuid,
            display_name=name,
        ),
        message_type="text",
        text=text,
        received_at=datetime.now(UTC),
    )


@pytest.fixture
async def tenant_id() -> AsyncIterator[str]:
    tid = f"t_fus_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Test P3')", (tid,)
            )
        await conn.commit()
    yield tid
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            for tabla in (
                "operational_alerts",
                "audit_logs",
                "turn_traces",
                "conversation_events",
                "conversation_topics",
                "conversation_vectors",
                "conversation_summaries",
                "customer_memories",
                "customer_profiles",
                "outbox_messages",
                "inbox_messages",
                "conversations",
                "customers",
                "tenants",
            ):
                await cur.execute(f"DELETE FROM {tabla} WHERE tenant_id = %s", (tid,))
        await conn.commit()


@pytest.mark.asyncio
async def test_1_ficha_telefono_y_ficha_bsuid_se_fusionan_y_mensaje_entra(tenant_id: str) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        c_tel = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
        )
        c_bsuid = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(business_scoped_user_id=bsuid)
        )
        assert c_tel != c_bsuid
        await conn.commit()

        guardados, _ = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-1", phone=tel, bsuid=bsuid, text="ambos")],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()
        assert len(guardados) == 1

        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, phone_number, business_scoped_user_id FROM customers "
                "WHERE tenant_id = %s",
                (tenant_id,),
            )
            filas = await cur.fetchall()
        assert len(filas) == 1
        assert int(filas[0]["id"]) == c_tel
        assert filas[0]["phone_number"] == tel
        assert filas[0]["business_scoped_user_id"] == bsuid


@pytest.mark.asyncio
async def test_2_conserva_conversaciones_mensajes_temas_y_resumenes_de_las_dos(
    tenant_id: str,
) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        g1, convs1 = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-tel", phone=tel, text="desde tel")],
            tenant_id=tenant_id,
            payload={},
        )
        g2, convs2 = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-bsuid", bsuid=bsuid, text="desde bsuid")],
            tenant_id=tenant_id,
            payload={},
        )
        assert len(g1) == 1 and len(g2) == 1
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM customers WHERE tenant_id = %s AND phone_number = %s",
                (tenant_id, tel),
            )
            c_tel = int((await cur.fetchone())["id"])  # type: ignore[index]
            await cur.execute(
                "SELECT id FROM customers WHERE tenant_id = %s AND business_scoped_user_id = %s",
                (tenant_id, bsuid),
            )
            c_bsuid = int((await cur.fetchone())["id"])  # type: ignore[index]
            await cur.execute(
                "INSERT INTO conversation_topics (tenant_id, conversation_id, customer_id, kind, "
                "status, data) VALUES (%s, %s, %s, 'compra', 'activo', '{}')",
                (tenant_id, convs2[0], c_bsuid),
            )
            await cur.execute(
                "INSERT INTO conversation_summaries (tenant_id, conversation_id, customer_id, "
                "summary_text) VALUES (%s, %s, %s, 'Resumen B')",
                (tenant_id, convs2[0], c_bsuid),
            )
            await cur.execute(
                "INSERT INTO conversation_events (tenant_id, conversation_id, kind, payload) "
                "VALUES (%s, %s, 'pedido_creado', '{\"codigo\": \"PED-1\"}')",
                (tenant_id, convs2[0]),
            )
        await conn.commit()

        # Llega mensaje con ambos identificadores -> fusiona.
        await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-tel", phone=tel, bsuid=bsuid, text="juntos")],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()

        async with conn.cursor() as cur:
            for tabla in (
                "conversations",
                "inbox_messages",
                "conversation_topics",
                "conversation_summaries",
            ):
                await cur.execute(
                    f"SELECT DISTINCT customer_id FROM {tabla} WHERE tenant_id = %s",
                    (tenant_id,),
                )
                ids = {int(r["customer_id"]) for r in await cur.fetchall()}
                assert ids == {c_tel}, f"{tabla} aún apunta a {ids}"
            await cur.execute(
                "SELECT COUNT(*) AS n FROM inbox_messages WHERE tenant_id = %s", (tenant_id,)
            )
            assert int((await cur.fetchone())["n"]) == 3  # type: ignore[index]
            await cur.execute(
                "SELECT COUNT(*) AS n FROM operational_alerts WHERE tenant_id = %s", (tenant_id,)
            )
            assert int((await cur.fetchone())["n"]) >= 1  # type: ignore[index]


@pytest.mark.asyncio
async def test_3_recuerdos_con_misma_clave_queda_el_mas_reciente(tenant_id: str) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    ahora = datetime.now(UTC)
    antes = ahora - timedelta(hours=2)
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        c_tel = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
        )
        c_bsuid = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(business_scoped_user_id=bsuid)
        )
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO customer_memories (tenant_id, customer_id, memory_key, memory_value, "
                "category, provenance, updated_at) "
                "VALUES (%s, %s, 'nombre', 'Viejo', 'context', 'customer_stated', %s)",
                (tenant_id, c_tel, antes),
            )
            await cur.execute(
                "INSERT INTO customer_memories (tenant_id, customer_id, memory_key, memory_value, "
                "category, provenance, updated_at) "
                "VALUES (%s, %s, 'nombre', 'Nuevo', 'context', 'customer_stated', %s)",
                (tenant_id, c_bsuid, ahora),
            )
            await cur.execute(
                "INSERT INTO customer_memories (tenant_id, customer_id, memory_key, memory_value, "
                "category, provenance, updated_at) "
                "VALUES (%s, %s, 'zona', 'Norte', 'address', 'customer_stated', %s)",
                (tenant_id, c_bsuid, ahora),
            )
        await conn.commit()

        await repository.upsert_customer(
            conn,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_number=tel, business_scoped_user_id=bsuid),
        )
        await conn.commit()

        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT memory_key, memory_value FROM customer_memories "
                "WHERE tenant_id = %s AND customer_id = %s ORDER BY memory_key",
                (tenant_id, c_tel),
            )
            filas = {r["memory_key"]: r["memory_value"] for r in await cur.fetchall()}
        assert filas == {"nombre": "Nuevo", "zona": "Norte"}


@pytest.mark.asyncio
async def test_4_perfiles_en_ambas_queda_el_de_la_ficha_con_telefono(tenant_id: str) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        c_tel = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
        )
        c_bsuid = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(business_scoped_user_id=bsuid)
        )
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO customer_profiles (customer_id, tenant_id, preferred_delivery_type) "
                "VALUES (%s, %s, 'delivery')",
                (c_tel, tenant_id),
            )
            await cur.execute(
                "INSERT INTO customer_profiles (customer_id, tenant_id, preferred_delivery_type) "
                "VALUES (%s, %s, 'recojo')",
                (c_bsuid, tenant_id),
            )
        await conn.commit()

        await repository.upsert_customer(
            conn,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_number=tel, business_scoped_user_id=bsuid),
        )
        await conn.commit()

        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT customer_id, preferred_delivery_type FROM customer_profiles "
                "WHERE tenant_id = %s",
                (tenant_id,),
            )
            filas = await cur.fetchall()
        assert len(filas) == 1
        assert int(filas[0]["customer_id"]) == c_tel
        assert filas[0]["preferred_delivery_type"] == "delivery"


@pytest.mark.asyncio
async def test_5_datos_contradictorios_no_se_fusiona_y_mensaje_entra(tenant_id: str) -> None:
    tel1 = f"+5917{str(uuid.uuid4().int)[:7]}"
    tel2 = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid1 = f"bsuid_{uuid.uuid4().hex[:10]}"
    bsuid2 = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        c1 = await repository.upsert_customer(
            conn,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_number=tel1, business_scoped_user_id=bsuid1),
        )
        c2 = await repository.upsert_customer(
            conn,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_number=tel2, business_scoped_user_id=bsuid2),
        )
        await conn.commit()

        # Llega un mensaje mezclando bsuid1 con tel2: contradicción -> no fusiona, mensaje entra.
        guardados, _ = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-c", phone=tel2, bsuid=bsuid1, text="raro")],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()
        assert len(guardados) == 1

        async with conn.cursor() as cur:
            await cur.execute("SELECT id FROM customers WHERE tenant_id = %s", (tenant_id,))
            ids = {int(r["id"]) for r in await cur.fetchall()}
        assert ids == {c1, c2}


@pytest.mark.asyncio
async def test_6_dos_primeros_mensajes_simultaneos_una_ficha_y_dos_mensajes(
    tenant_id: str,
) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"

    async def entrar(texto_msg: str) -> list[int]:
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
            g, _ = await guardar_entrantes(
                conn,
                [
                    _msg(
                        tenant_id=tenant_id,
                        chat_id="chat-sim",
                        phone=tel,
                        bsuid=bsuid,
                        text=texto_msg,
                    )
                ],
                tenant_id=tenant_id,
                payload={},
            )
            await conn.commit()
            return g

    g1, g2 = await asyncio.gather(entrar("hola 1"), entrar("hola 2"))
    assert len(g1) == 1 and len(g2) == 1

    async with (
        get_db_connection(AJUSTES, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute("SELECT COUNT(*) AS n FROM customers WHERE tenant_id = %s", (tenant_id,))
        assert int((await cur.fetchone())["n"]) == 1  # type: ignore[index]
        await cur.execute(
            "SELECT COUNT(*) AS n FROM inbox_messages WHERE tenant_id = %s", (tenant_id,)
        )
        assert int((await cur.fetchone())["n"]) == 2  # type: ignore[index]


@pytest.mark.asyncio
async def test_7_dos_lotes_simultaneos_orden_inverso_sin_bloqueo_mutuo(tenant_id: str) -> None:
    tel_a = f"+5917{str(uuid.uuid4().int)[:7]}"
    tel_b = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid_a = f"bsuid_a_{uuid.uuid4().hex[:8]}"
    bsuid_b = f"bsuid_b_{uuid.uuid4().hex[:8]}"

    async def lote(msgs: list[NormalizedMessage]) -> list[int]:
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
            g, _ = await guardar_entrantes(conn, msgs, tenant_id=tenant_id, payload={})
            await conn.commit()
            return g

    lote_ab = [
        _msg(tenant_id=tenant_id, chat_id="ca", phone=tel_a, bsuid=bsuid_a, text="A1"),
        _msg(tenant_id=tenant_id, chat_id="cb", phone=tel_b, bsuid=bsuid_b, text="B1"),
    ]
    lote_ba = [
        _msg(tenant_id=tenant_id, chat_id="cb", phone=tel_b, bsuid=bsuid_b, text="B2"),
        _msg(tenant_id=tenant_id, chat_id="ca", phone=tel_a, bsuid=bsuid_a, text="A2"),
    ]

    r1, r2 = await asyncio.wait_for(asyncio.gather(lote(lote_ab), lote(lote_ba)), timeout=10.0)
    assert len(r1) == 2 and len(r2) == 2


@pytest.mark.asyncio
async def test_8_turno_en_curso_en_ficha_que_se_va_pospone_fusion_y_guarda_mensaje(
    tenant_id: str,
) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
        )
        _, convs_b = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-b", bsuid=bsuid, text="en turno")],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()

    # Otra conexión mantiene el lock de turno sobre la conversación de la ficha BSUID.
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn_turno:
        await acquire_conversation_turn_lock(
            conn_turno, tenant_id=tenant_id, conversation_id=convs_b[0], wait=True
        )
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn_wh:
            guardados, _ = await asyncio.wait_for(
                guardar_entrantes(
                    conn_wh,
                    [
                        _msg(
                            tenant_id=tenant_id,
                            chat_id="chat-t",
                            phone=tel,
                            bsuid=bsuid,
                            text="hola",
                        )
                    ],
                    tenant_id=tenant_id,
                    payload={},
                ),
                timeout=3.0,
            )
            await conn_wh.commit()
            assert len(guardados) == 1

            async with conn_wh.cursor() as cur:
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM customers WHERE tenant_id = %s", (tenant_id,)
                )
                # Siguen existiendo las 2 fichas porque la fusión se pospuso.
                assert int((await cur.fetchone())["n"]) == 2  # type: ignore[index]
        await conn_turno.rollback()


@pytest.mark.asyncio
async def test_9_fusion_antes_de_tomar_bloqueo_el_turno_usa_ficha_que_quedo(
    tenant_id: str,
) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        c_tel = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
        )
        _, convs_b = await guardar_entrantes(
            conn,
            [_msg(tenant_id=tenant_id, chat_id="chat-b", bsuid=bsuid, text="qué llaves tienen?")],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()

    # Simulamos que la conversación está bloqueada mientras se inicia el turno, y justo antes de
    # soltarla ocurre la fusión de la ficha BSUID hacia la ficha con teléfono.
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn_hold:
        await acquire_conversation_turn_lock(
            conn_hold, tenant_id=tenant_id, conversation_id=convs_b[0], wait=True
        )
        arm = ArmFisico()
        kapso = Kapso()
        tarea_turno = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=AJUSTES,
                tenant_id=tenant_id,
                conversation_db_id=convs_b[0],
                gateway=IA(texto("Hola")),  # type: ignore[arg-type]
                arm=arm,  # type: ignore[arg-type]
                adapter=kapso,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.15)
        # Fusionamos en la misma conexión con el lock (simula fin de transacción previa).
        await repository.upsert_customer(
            conn_hold,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_number=tel, business_scoped_user_id=bsuid),
        )
        await conn_hold.commit()

        res = await tarea_turno
        assert res["status"] == "processed"
        assert kapso.enviados, "debió enviar respuesta"

    async with (
        get_db_connection(AJUSTES, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute("SELECT customer_id FROM turn_traces WHERE tenant_id = %s", (tenant_id,))
        trazas = [r["customer_id"] for r in await cur.fetchall()]
    assert trazas == [str(c_tel)], f"enviados={kapso.enviados!r}"


@pytest.mark.asyncio
async def test_10_mismo_telefono_en_otro_negocio_no_se_toca(tenant_id: str) -> None:
    otro_tenant = f"t_otro_{uuid.uuid4().hex[:10]}"
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    try:
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Otro Negocio')",
                    (otro_tenant,),
                )
            c_otro = await repository.upsert_customer(
                conn, tenant_id=otro_tenant, identity=CustomerIdentity(phone_number=tel)
            )
            c_tel = await repository.upsert_customer(
                conn, tenant_id=tenant_id, identity=CustomerIdentity(phone_number=tel)
            )
            await repository.upsert_customer(
                conn, tenant_id=tenant_id, identity=CustomerIdentity(business_scoped_user_id=bsuid)
            )
            await conn.commit()

            await repository.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(phone_number=tel, business_scoped_user_id=bsuid),
            )
            await conn.commit()

            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id, business_scoped_user_id FROM customers WHERE tenant_id = %s",
                    (otro_tenant,),
                )
                otro = await cur.fetchone()
            assert otro is not None
            assert int(otro["id"]) == c_otro
            assert otro["business_scoped_user_id"] is None
            assert c_tel != c_otro
    finally:
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (otro_tenant,))
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (otro_tenant,))
            await conn.commit()


async def test_11_turno_de_la_ficha_que_queda_no_frena_al_webhook(tenant_id: str) -> None:
    tel = f"+5917{str(uuid.uuid4().int)[:7]}"
    bsuid = f"bsuid_{uuid.uuid4().hex[:10]}"
    async with get_db_connection(AJUSTES, register_pgvector=False) as conn:
        _, convs = await guardar_entrantes(
            conn,
            [
                _msg(tenant_id=tenant_id, chat_id="chat-t", phone=tel),
                _msg(tenant_id=tenant_id, chat_id="chat-b", bsuid=bsuid),
            ],
            tenant_id=tenant_id,
            payload={},
        )
        await conn.commit()

    async with get_db_connection(AJUSTES, register_pgvector=False) as conn_turno:
        # El turno abrió un tema (retiene la ficha con teléfono) y espera a Claude.
        async with conn_turno.cursor() as cur:
            await cur.execute(
                "INSERT INTO conversation_topics (tenant_id, customer_id, conversation_id) "
                "SELECT tenant_id, customer_id, id FROM conversations WHERE id = %s",
                (convs[0],),
            )
        async with get_db_connection(AJUSTES, register_pgvector=False) as conn_wh:
            guardados, _ = await asyncio.wait_for(
                guardar_entrantes(
                    conn_wh,
                    [_msg(tenant_id=tenant_id, chat_id="chat-b", phone=tel, bsuid=bsuid)],
                    tenant_id=tenant_id,
                    payload={},
                ),
                timeout=3.0,
            )
            await conn_wh.commit()
            assert len(guardados) == 1
        await conn_turno.commit()

    async with get_db_connection(AJUSTES, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("SELECT id FROM customers WHERE tenant_id = %s", (tenant_id,))
        assert len(await cur.fetchall()) == 1
