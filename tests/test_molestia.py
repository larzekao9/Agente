"""Clientes que solo molestan: se cuentan los mensajes fuera de tema y al tercero se corta."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from nova.agente.cerebro import _repite_lo_dicho
from nova.channel import repository
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.security.handoff import (
    escalate_conversation_to_human,
    estado_handoff,
    maybe_release_stale_handoff,
    resume_conversation_from_handoff,
)
from nova.security.molestia import (
    MOTIVO_CORTE,
    anotar_turno,
    es_corte,
    fuera_de_tema_seguidos,
    hay_que_cortar,
    mensaje_de_corte,
)


async def _conversacion(conn: Any) -> tuple[int, int]:
    tag = str(uuid.uuid4().int)[:8]
    cliente = await repository.upsert_customer(
        conn, tenant_id="default", identity=CustomerIdentity(phone_number=f"5916{tag}")
    )
    conv = await repository.upsert_conversation(
        conn,
        tenant_id="default",
        customer_id=cliente,
        channel="whatsapp",
        external_conversation_id=f"conv_molestia_{tag}",
        last_inbound_at=None,
    )
    return cliente, conv


async def _borrar(conn: Any, cliente: int, conv: int) -> None:
    async with conn.cursor() as cur:
        await cur.execute("DELETE FROM conversation_events WHERE conversation_id = %s", (conv,))
        await cur.execute("DELETE FROM audit_logs WHERE resource_id = %s", (str(conv),))
        await cur.execute("DELETE FROM conversations WHERE id = %s", (conv,))
        await cur.execute("DELETE FROM customers WHERE id = %s", (cliente,))
    await conn.commit()


async def test_los_fuera_de_tema_seguidos_suman_y_uno_de_la_tienda_vuelve_a_cero() -> None:
    async with get_db_connection(get_settings(), register_pgvector=False) as conn:
        cliente, conv = await _conversacion(conn)
        try:
            args = {"tenant_id": "default", "conversation_id": conv}
            assert await anotar_turno(conn, **args, peso=1) == 1
            assert await anotar_turno(conn, **args, peso=1) == 2
            assert await anotar_turno(conn, **args, peso=0) == 0
            assert await anotar_turno(conn, **args, peso=2) == 2  # insulto pesa doble
            assert not hay_que_cortar(2)
            assert hay_que_cortar(await anotar_turno(conn, **args, peso=1))
        finally:
            await _borrar(conn, cliente, conv)


async def test_el_corte_dura_24_horas_y_al_devolverla_el_conteo_vuelve_a_cero() -> None:
    async with get_db_connection(get_settings(), register_pgvector=False) as conn:
        cliente, conv = await _conversacion(conn)
        args = {"tenant_id": "default", "conversation_id": conv}
        try:
            await anotar_turno(conn, **args, peso=3)
            await escalate_conversation_to_human(
                conn, **args, customer_id=cliente, reason=f"{MOTIVO_CORTE}: 3 seguidos"
            )
            assert es_corte((await estado_handoff(conn, **args)).motivo)
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE audit_logs SET created_at = NOW() - INTERVAL '2 hours' "
                    "WHERE resource_id = %s",
                    (str(conv),),
                )
            # A los 15 minutos un pedido de persona normal se libera; un corte no.
            assert not await maybe_release_stale_handoff(conn, **args, timeout_minutes=15)
            await resume_conversation_from_handoff(
                conn, **args, actor_username="dueno", actor_role="owner"
            )
            assert await fuera_de_tema_seguidos(conn, **args) == 0
        finally:
            await _borrar(conn, cliente, conv)


def test_el_mensaje_de_corte_nombra_la_tienda() -> None:
    assert "*Casa Electro Andina*" in mensaje_de_corte("Casa Electro Andina")
    assert not es_corte("Cliente pidió una persona") and not es_corte(None)


@pytest.mark.parametrize(
    ("nueva", "repite"),
    [
        ("No entiendo. ¿En qué le ayudo?", True),
        ("no entiendo, ¿en qué le ayudo?", True),
        ("Tenemos ofertas en cocina. ¿Le muestro?", False),
    ],
)
def test_detecta_el_bucle_de_la_misma_respuesta(nueva: str, repite: bool) -> None:
    charla = [
        {"role": "user", "content": "jajaja"},
        {"role": "assistant", "content": "No entiendo. ¿En qué le ayudo?"},
    ]
    assert _repite_lo_dicho(nueva, charla) is repite
