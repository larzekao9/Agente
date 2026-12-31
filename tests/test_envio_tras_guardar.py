"""Pruebas de envío tras confirmar en base y commit por mensaje (Punto 2)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import SecretStr

from nova.channel import dispatcher, repository
from nova.channel.kapso_adapter import KapsoAdapter
from nova.infra.db import get_db_connection
from nova.orchestration import turn_service
from tests.apoyo_fusion import AJUSTES, IA, ArmFisico, Cliente, Kapso
from tests.test_agente_herramientas import texto

pytestmark = pytest.mark.integration


@pytest.fixture
async def cliente() -> AsyncIterator[Cliente]:
    c = Cliente()
    await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Prueba Punto 2')")
    yield c
    await c.limpiar()


@pytest.mark.asyncio
async def test_1_otra_conexion_ve_inbox_processed_y_outbox_antes_de_enviar(
    cliente: Cliente,
) -> None:
    await cliente.escribe("hola")
    visto: dict[str, Any] = {}

    class AdaptadorInspector(Kapso):
        async def send_text(self, recipient: str, text: str) -> str:
            async with (
                get_db_connection(cliente.settings, register_pgvector=False) as conn2,
                conn2.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT status FROM inbox_messages WHERE tenant_id = %s "
                    "AND conversation_id = %s",
                    (cliente.tenant, cliente.conv),
                )
                inbox_rows = await cur.fetchall()
                await cur.execute(
                    "SELECT status FROM outbox_messages WHERE tenant_id = %s "
                    "AND conversation_id = %s",
                    (cliente.tenant, cliente.conv),
                )
                outbox_rows = await cur.fetchall()
            visto["inbox"] = [r["status"] for r in inbox_rows]
            visto["outbox"] = [r["status"] for r in outbox_rows]
            return await super().send_text(recipient, text)

    kapso = AdaptadorInspector()
    await turn_service.process_conversation_turn(
        settings=cliente.settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=IA(texto("Hola, ¿en qué le ayudo?")),  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=kapso,  # type: ignore[arg-type]
    )

    assert visto["inbox"] == ["processed"]
    assert visto["outbox"] == ["pending"]


@pytest.mark.asyncio
async def test_2_fallo_inesperado_en_envio_no_repite_turno_y_deja_outbox_pending(
    cliente: Cliente,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await cliente.escribe("hola")
    ia = IA(texto("Respuesta guardada"))

    async def boom(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("fallo inesperado al despachar")

    monkeypatch.setattr(turn_service, "dispatch_outbox_batch", boom)

    res = await turn_service.process_conversation_turn(
        settings=cliente.settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=ia,  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=Kapso(),  # type: ignore[arg-type]
    )

    assert res["status"] == "processed"
    assert ia.llamadas == 1

    # Un segundo turno no repite el cerebro porque el inbox ya quedó processed.
    res2 = await turn_service.process_conversation_turn(
        settings=cliente.settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=ia,  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=Kapso(),  # type: ignore[arg-type]
    )
    assert res2["status"] == "no_pending"
    assert ia.llamadas == 1

    async with (
        get_db_connection(cliente.settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT status FROM outbox_messages WHERE tenant_id = %s AND conversation_id = %s",
            (cliente.tenant, cliente.conv),
        )
        statuses = [r["status"] for r in await cur.fetchall()]
    assert statuses == ["pending"]


@pytest.mark.asyncio
async def test_3_lote_de_3_se_corta_en_tercero_al_reanudar_solo_sale_tercero(
    cliente: Cliente,
) -> None:
    await cliente.escribe("hola")
    async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
        for i in (1, 2, 3):
            await repository.enqueue_outbox_message(
                conn,
                tenant_id=cliente.tenant,
                conversation_db_id=cliente.conv,
                idempotency_key=f"lote3:{i}",
                delivery_mode="text",
                payload={"text": f"Mensaje {i}"},
            )
        await conn.commit()

    class CaidaEnTercero(BaseException):
        pass

    enviados_antes: list[str] = []

    class KapsoCaeEn3(Kapso):
        async def send_text(self, recipient: str, text: str) -> str:
            if "Mensaje 3" in text:
                raise CaidaEnTercero("proceso muerto en el 3ro")
            enviados_antes.append(text)
            return f"wamid.{uuid.uuid4().hex}"

    with pytest.raises(CaidaEnTercero):
        async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
            await dispatcher.dispatch_outbox_batch(
                conn,
                tenant_id=cliente.tenant,
                adapter=KapsoCaeEn3(),  # type: ignore[arg-type]
                conversation_id=cliente.conv,
            )

    assert enviados_antes == ["Mensaje 1", "Mensaje 2"]

    kapso_sano = Kapso()
    async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
        await dispatcher.dispatch_outbox_batch(
            conn,
            tenant_id=cliente.tenant,
            adapter=kapso_sano,  # type: ignore[arg-type]
            conversation_id=cliente.conv,
        )

    assert kapso_sano.enviados == ["Mensaje 3"]


@pytest.mark.asyncio
async def test_4_dos_despachos_simultaneos_cada_mensaje_sale_una_vez_y_en_orden(
    cliente: Cliente,
) -> None:
    await cliente.escribe("hola")
    async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
        for i in (1, 2, 3):
            await repository.enqueue_outbox_message(
                conn,
                tenant_id=cliente.tenant,
                conversation_db_id=cliente.conv,
                idempotency_key=f"conc:{i}",
                delivery_mode="text",
                payload={"text": f"Orden {i}"},
            )
        await conn.commit()

    enviados: list[str] = []

    class KapsoLento(Kapso):
        async def send_text(self, recipient: str, text: str) -> str:
            await asyncio.sleep(0.05)
            enviados.append(text)
            return f"wamid.{uuid.uuid4().hex}"

    async def despachar() -> list[dict[str, Any]]:
        async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
            return await dispatcher.dispatch_outbox_batch(
                conn,
                tenant_id=cliente.tenant,
                adapter=KapsoLento(),  # type: ignore[arg-type]
            )

    await asyncio.gather(despachar(), despachar())
    # Si un trabajador saltó por lock, un barrido final entrega cualquier remanente;
    # lo importante es que nada salga dos veces ni fuera de orden.
    await despachar()

    assert enviados == ["Orden 1", "Orden 2", "Orden 3"]


@pytest.mark.asyncio
async def test_5_respuesta_partida_en_varios_mensajes_sale_completa_y_en_orden(
    cliente: Cliente,
) -> None:
    await cliente.escribe("muéstrame todo")
    # Respuesta larga (> 4000 caracteres) para forzar partición en varias filas de outbox.
    parte1 = "BLOQUE_UNO " + ("a" * 3500)
    parte2 = "BLOQUE_DOS " + ("b" * 1500)
    largo = f"{parte1}\n\n{parte2}"

    kapso = Kapso()
    await turn_service.process_conversation_turn(
        settings=cliente.settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=IA(texto(largo)),  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=kapso,  # type: ignore[arg-type]
    )

    assert len(kapso.enviados) >= 2
    assert "BLOQUE_UNO" in kapso.enviados[0]
    assert "BLOQUE_DOS" in kapso.enviados[-1]


@pytest.mark.asyncio
async def test_6_turno_cliente_a_no_despacha_mensajes_cliente_b(
    cliente: Cliente,
) -> None:
    await cliente.escribe("hola soy A")
    # Crear cliente B en el mismo tenant con un outbox pendiente.
    cliente_b = Cliente(settings=cliente.settings)
    cliente_b.tenant = cliente.tenant
    await cliente_b.escribe("hola soy B")
    async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
        await repository.enqueue_outbox_message(
            conn,
            tenant_id=cliente.tenant,
            conversation_db_id=cliente_b.conv,
            idempotency_key="outbox-b-1",
            delivery_mode="text",
            payload={"text": "Mensaje exclusivo para B"},
        )
        await conn.commit()

    kapso = Kapso()
    await turn_service.process_conversation_turn(
        settings=cliente.settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=IA(texto("Respuesta para A")),  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=kapso,  # type: ignore[arg-type]
    )

    assert len(kapso.enviados) == 1
    assert "Respuesta para A" in kapso.enviados[0]
    async with (
        get_db_connection(cliente.settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT status FROM outbox_messages WHERE tenant_id = %s AND conversation_id = %s",
            (cliente.tenant, cliente_b.conv),
        )
        statuses_b = [r["status"] for r in await cur.fetchall()]
    assert statuses_b == ["pending"]


@pytest.mark.asyncio
async def test_7_desarrollo_sin_adaptador_inyectado_chat_simulado_no_sale_por_whatsapp_real(
    cliente: Cliente,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await cliente.escribe("hola desde sim")
    async with get_db_connection(cliente.settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO sim_messages "
                "(tenant_id, chat_id, external_message_id, direction, text_body) "
                "VALUES (%s, %s, %s, 'inbound', 'hola desde sim')",
                (cliente.tenant, cliente.chat, f"sim.{uuid.uuid4().hex}"),
            )
        await conn.commit()

    enviados_reales: list[str] = []

    async def fake_send_text(self: KapsoAdapter, *, recipient: str, text: str) -> str:
        enviados_reales.append(text)
        return "wamid.real"

    monkeypatch.setattr(KapsoAdapter, "send_text", fake_send_text)
    monkeypatch.setattr(
        KapsoAdapter, "marcar_leido_y_escribiendo", lambda *_a, **_kw: asyncio.sleep(0)
    )

    dev_settings = AJUSTES.model_copy(
        update={
            "nova_env": "development",
            "kapso_api_key": SecretStr("fake-key-for-test"),
        }
    )

    await turn_service.process_conversation_turn(
        settings=dev_settings,
        tenant_id=cliente.tenant,
        conversation_db_id=cliente.conv,
        gateway=IA(texto("No debe salir a WhatsApp real")),  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        adapter=None,
    )

    assert enviados_reales == []
