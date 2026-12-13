"""Tarea 5: volver de atención humana al agente vía evento `atencion_finalizada`."""

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from nova.channel import repository
from nova.channel.arm_events_router import ArmEvent
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.main import app
from nova.security.arm_events_auth import compute_arm_event_signature
from nova.security.handoff import (
    escalate_conversation_to_human,
    is_conversation_in_handoff,
)

SECRET = "secreto-de-prueba-task5-0123456789"


def _post_event(client: TestClient, event: ArmEvent, *, secret: str = SECRET):  # type: ignore[no-untyped-def]
    raw = json.dumps(event.model_dump(mode="json")).encode("utf-8")
    ts = str(int(time.time()))
    sig = compute_arm_event_signature(raw, ts, secret)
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
async def test_atencion_finalizada_resumes_handoff_without_sending_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
            external_conversation_id=f"conv_t5_{tag}",
            last_inbound_at=None,
        )
        await escalate_conversation_to_human(
            conn,
            tenant_id="default",
            conversation_id=conversation_id,
            customer_id=customer_id,
            reason="Cliente pidió hablar con una persona",
            trigger="customer_request",
            recent_messages=["Quiero hablar con una persona"],
        )
        await conn.commit()

        assert await is_conversation_in_handoff(
            conn, tenant_id="default", conversation_id=conversation_id
        )

    client = TestClient(app)
    event = ArmEvent(
        id=f"evt_t5_{uuid.uuid4()}",
        tipo="atencion_finalizada",
        tenantId="default",
        resourceId=f"wa:+{phone}",
        datos={"tareaId": 42},
    )

    try:
        resp = _post_event(client, event)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "resumed"
        assert body["conversation_id"] == conversation_id

        # Idempotencia: reenvío con el mismo Delivery-Id devuelve duplicate
        dup = _post_event(client, event)
        assert dup.status_code == 200
        assert dup.json()["status"] == "duplicate"

        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert not await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )

            # No debe encolar ningún mensaje automático en outbox_messages
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT count(*)::int AS n FROM outbox_messages WHERE conversation_id = %s",
                    (conversation_id,),
                )
                row = await cur.fetchone()
                assert row is not None and int(row["n"]) == 0
    finally:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM arm_event_deliveries WHERE delivery_id = %s",
                    (event.id,),
                )
                await cur.execute(
                    "DELETE FROM audit_logs WHERE resource_id = %s",
                    (str(conversation_id),),
                )
                await cur.execute(
                    "DELETE FROM conversations WHERE id = %s",
                    (conversation_id,),
                )
                await cur.execute("DELETE FROM customers WHERE id = %s", (customer_id,))
            await conn.commit()
        get_settings.cache_clear()
