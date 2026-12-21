"""Fase 3: receptor de eventos del ARM (firma, ventana, deduplicación, mensaje)."""

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from nova.channel import repository
from nova.channel.arm_events_router import ArmEvent, compose_event_message
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.main import app
from nova.security.arm_events_auth import compute_arm_event_signature, verify_arm_event_signature

SECRET = "secreto-de-prueba-eventos-0123456789"


def _event(tipo: str, **extra: object) -> ArmEvent:
    base: dict[str, object] = {
        "id": f"evt_{uuid.uuid4()}",
        "tipo": tipo,
        "tenantId": "default",
        "pedidoCodigo": "P-0007",
        "resourceId": "wa:+59170000001",
        "datos": {},
    }
    base.update(extra)
    return ArmEvent.model_validate(base)


def test_signature_window_and_tampering() -> None:
    body = b'{"id":"evt_1"}'
    ts = str(int(time.time()))
    sig = compute_arm_event_signature(body, ts, SECRET)
    assert verify_arm_event_signature(body, signature=sig, timestamp=ts, secret=SECRET)
    assert not verify_arm_event_signature(body + b" ", signature=sig, timestamp=ts, secret=SECRET)
    assert not verify_arm_event_signature(body, signature=sig, timestamp=ts, secret="otro" * 6)
    assert not verify_arm_event_signature(body, signature=None, timestamp=ts, secret=SECRET)
    assert not verify_arm_event_signature(body, signature=sig, timestamp="x", secret=SECRET)
    vieja = str(int(time.time()) - 301)
    sig_vieja = compute_arm_event_signature(body, vieja, SECRET)
    assert not verify_arm_event_signature(body, signature=sig_vieja, timestamp=vieja, secret=SECRET)
    assert not verify_arm_event_signature(body, signature=sig, timestamp=ts, secret="")


def test_messages_are_written_by_code_from_the_event() -> None:
    aprobado = compose_event_message(_event("pago_aprobado", datos={"tipoEntrega": "delivery"}))
    assert "P-0007" in aprobado and "confirmado" in aprobado and "ubicación" in aprobado
    assert "ubicación" not in compose_event_message(
        _event("pago_aprobado", datos={"tipoEntrega": "recojo"})
    )
    rechazado = compose_event_message(
        _event("pago_rechazado", datos={"motivo": "El monto no coincide"})
    )
    assert "no coincide" in rechazado and "comprobante nuevo" in rechazado
    cotizado = compose_event_message(
        _event("envio_cotizado", datos={"costoEnvioBs": 15, "transportista": "Moto Express"})
    )
    assert "Bs 15,00" in cotizado and "Moto Express" in cotizado
    assert "en camino" in compose_event_message(_event("pedido_en_camino"))
    assert "listo para recoger" in compose_event_message(_event("pedido_listo_para_recoger"))
    assert "entregado" in compose_event_message(_event("pedido_entregado"))
    assert "devolución" in compose_event_message(_event("devolucion_aprobada"))
    assert "delivery" in compose_event_message(_event("pago_envio_aprobado"))
    envio = compose_event_message(_event("pago_envio_rechazado", datos={"motivo": "No se ve."}))
    assert "Motivo: No se ve." in envio and "comprobante nuevo" in envio
    devolucion = compose_event_message(_event("devolucion_rechazada", datos={"motivo": "Usado"}))
    assert "no fue aprobada" in devolucion and "Motivo: Usado." in devolucion
    cancelado = compose_event_message(_event("pedido_cancelado", datos={"hayPago": True}))
    assert "cancelado" in cancelado and "lo revisará" in cancelado
    assert "pago" not in compose_event_message(_event("pedido_cancelado"))


def _post(
    client: TestClient,
    event: ArmEvent | dict[str, object],
    *,
    secret: str = SECRET,
    timestamp: str | None = None,
    tamper: bool = False,
):  # type: ignore[no-untyped-def]
    raw = json.dumps(event if isinstance(event, dict) else event.model_dump(mode="json")).encode()
    ts = timestamp or str(int(time.time()))
    sig = compute_arm_event_signature(raw, ts, secret)
    delivery = event["id"] if isinstance(event, dict) else event.id
    return client.post(
        "/arm/events",
        content=raw + (b" " if tamper else b""),
        headers={
            "Content-Type": "application/json",
            "X-Arm-Signature": sig,
            "X-Arm-Timestamp": ts,
            "X-Arm-Delivery-Id": str(delivery),
        },
    )


@pytest.mark.integration
async def test_receiver_verifies_dedupes_and_queues_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARM_EVENTS_SECRET", SECRET)
    monkeypatch.setenv("KAPSO_API_KEY", "")  # no se envía a Kapso: el mensaje queda en outbox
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
            external_conversation_id=f"conv_ev_{tag}",
            last_inbound_at=None,
        )
        await conn.commit()

    client = TestClient(app)
    try:
        ev = _event("pago_aprobado", resourceId=f"wa:+{phone}", datos={"tipoEntrega": "recojo"})

        assert _post(client, ev, secret="incorrecto-incorrecto-123").status_code == 401
        assert _post(client, ev, tamper=True).status_code == 401
        assert _post(client, ev, timestamp=str(int(time.time()) - 600)).status_code == 401

        first = _post(client, ev)
        assert first.status_code == 200 and first.json()["status"] == "queued"
        again = _post(client, ev)  # el ARM entrega al menos una vez: el mismo id no duplica
        assert again.status_code == 200 and again.json()["status"] == "duplicate"

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT payload_json, fallback_template_name, fallback_template_params, status "
                "FROM outbox_messages WHERE conversation_id = %s",
                (conversation_id,),
            )
            rows = await cur.fetchall()
        assert len(rows) == 1
        assert (
            "P-0007" in rows[0]["payload_json"]["text"]
            and "confirmado" in rows[0]["payload_json"]["text"]
        )
        assert rows[0]["fallback_template_name"] == "pago_confirmado"
        assert rows[0]["fallback_template_params"] == ["P-0007"]

        unknown = {**ev.model_dump(mode="json"), "id": f"evt_{uuid.uuid4()}", "tipo": "tipo_nuevo"}
        assert _post(client, unknown).json()["status"] == "ignored"

        sin_cliente = _event("pedido_entregado", resourceId="wa:+59100000000")
        assert _post(client, sin_cliente).json()["status"] == "no_conversation"
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM outbox_messages WHERE conversation_id = %s", (conversation_id,)
            )
            await cur.execute(
                "DELETE FROM arm_event_deliveries WHERE tenant_id = 'default' "
                "AND event_type IN ('pago_aprobado','pedido_entregado','tipo_nuevo')"
            )
            await cur.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))
            await cur.execute("DELETE FROM customers WHERE id = %s", (customer_id,))
            await conn.commit()
        get_settings.cache_clear()
