"""Pruebas de pase a persona: aviso fallido, atencion_tomada y reactivación a los 15 min."""

from __future__ import annotations

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from nova.agente.cerebro import turno_con_herramientas
from nova.channel import repository
from nova.channel.arm_events_router import ArmEvent
from nova.channel.models import CustomerIdentity
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.main import app
from nova.security.arm_events_auth import compute_arm_event_signature
from nova.security.handoff import (
    escalate_conversation_to_human,
    is_conversation_in_handoff,
    maybe_release_stale_handoff,
)
from tests.test_agente_herramientas import Arm, Claude, texto

SECRET = "secreto-fase3-atencion-0123456789"
AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")


async def test_failed_pedir_persona_does_not_silence_and_succeeds_when_arm_recovers() -> None:
    """Si pedirPersona falla, no silencia; cuando el ARM vuelve, pasa a persona normalmente."""
    arm = Arm()
    arm.persona_falla = True

    # 1. Pide una persona con el ARM caído -> NO silencia
    r1 = await turno_con_herramientas(
        gateway=Claude(texto("El sistema no respondió, intente de nuevo en un momento.")),
        arm=arm,
        settings=AJUSTES,
        tenant_id="ferreteria-f3",
        resource_id="wa:+59170000010",
        message_id="msg-human-1",
        user_input="quiero hablar con una persona",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    assert r1["handoff_requested"] is False

    # 2. El ARM vuelve -> pasa a persona y avisa
    arm.persona_falla = False
    r2 = await turno_con_herramientas(
        gateway=Claude(),
        arm=arm,
        settings=AJUSTES,
        tenant_id="ferreteria-f3",
        resource_id="wa:+59170000010",
        message_id="msg-human-2",
        user_input="quiero hablar con una persona",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    assert r2["handoff_requested"] is True
    assert len(arm.personas) == 1


def _post_arm_event(client: TestClient, event: ArmEvent):  # type: ignore[no-untyped-def]
    raw = json.dumps(event.model_dump(mode="json")).encode("utf-8")
    ts = str(int(time.time()))
    sig = compute_arm_event_signature(raw, ts, SECRET)
    return client.post(
        "/arm/events",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Arm-Signature": sig,
            "X-Arm-Timestamp": ts,
            "X-Arm-Delivery-Id": event.id,
        },
    )


@pytest.mark.integration
async def test_handoff_timeout_releases_untaken_but_respects_atencion_tomada(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§3.2 (Opción A): sin atencion_tomada a los 15 min se reactiva; con ella sigue callada."""
    monkeypatch.setenv("ARM_EVENTS_SECRET", SECRET)
    monkeypatch.setenv("KAPSO_API_KEY", "")
    get_settings.cache_clear()
    settings = get_settings()

    tag = str(uuid.uuid4().int)[:8]
    phone = f"5917{tag}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        customer_id = await repository.upsert_customer(
            conn, tenant_id="default", identity=CustomerIdentity(phone_number=phone)
        )
        conversation_id = await repository.upsert_conversation(
            conn,
            tenant_id="default",
            customer_id=customer_id,
            channel="whatsapp",
            external_conversation_id=f"conv_f3_{tag}",
            last_inbound_at=None,
        )
        await escalate_conversation_to_human(
            conn,
            tenant_id="default",
            conversation_id=conversation_id,
            customer_id=customer_id,
            reason="Cliente pidió una persona",
        )
        await conn.commit()

    ev_taken = ArmEvent(
        id=f"evt_taken_{uuid.uuid4()}",
        tipo="atencion_tomada",
        tenantId="default",
        resourceId=f"wa:+{phone}",
        datos={"tareaId": 77, "tomadoPor": "dueno"},
    )

    try:
        # A) Antes de 15 min: sigue en handoff
        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert not await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            assert await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )

            # B) Pasados 16 min desde que se pidió la persona SIN atencion_tomada: Nova se reactiva.
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE audit_logs SET created_at = NOW() - INTERVAL '16 minutes' "
                    "WHERE resource_type = 'conversation' AND resource_id = %s "
                    "AND action = 'handoff_to_human'",
                    (str(conversation_id),),
                )
            released = await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            await conn.commit()
            assert released is True
            assert not await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )

            # C) Nuevo escalamiento + llega `atencion_tomada` -> aunque pasen 20 min, NO interrumpe
            await escalate_conversation_to_human(
                conn,
                tenant_id="default",
                conversation_id=conversation_id,
                customer_id=customer_id,
                reason="Segundo pedido humano",
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE audit_logs SET created_at = NOW() - INTERVAL '20 minutes' "
                    "WHERE resource_type = 'conversation' AND resource_id = %s "
                    "AND action IN ('handoff_to_human', 'handoff_timeout_resume')",
                    (str(conversation_id),),
                )
            await conn.commit()

        client = TestClient(app)
        resp = _post_arm_event(client, ev_taken)
        assert resp.status_code == 200
        assert resp.json()["status"] == "taken"

        async with get_db_connection(settings, register_pgvector=False) as conn:
            released_taken = await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            assert released_taken is False
            assert await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )
    finally:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM arm_event_deliveries WHERE delivery_id = %s", (ev_taken.id,)
                )
                await cur.execute(
                    "DELETE FROM audit_logs WHERE resource_id = %s", (str(conversation_id),)
                )
                await cur.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))
                await cur.execute("DELETE FROM customers WHERE id = %s", (customer_id,))
            await conn.commit()
        get_settings.cache_clear()
