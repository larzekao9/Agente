"""Tarea 6: Webhook real de Kapso procesa en segundo plano y recupera pendientes."""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nova.arm.schemas import SalidaInformacionNegocio
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.main import create_app
from nova.orchestration.turn_service import recover_pending_inbox_conversations
from nova.security.webhook_auth import compute_kapso_signature
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto


class _FakeArm(Arm):
    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferretería Piloto",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. Central 123",
            ubicacionLink="",
            horarioTexto="Lunes a sábado 8:00 a 18:00",
            recojoDireccion="",
            recojoHorario="",
            metodosPago=[],
            qr=None,
        )


def _kapso_payload(conv_id: str, phone: str, msg_id: str, text: str) -> dict[str, Any]:
    return {
        "conversation": {"id": conv_id},
        "contact": {"phone_number": phone, "name": "Cliente Webhook"},
        "message": {
            "id": msg_id,
            "type": "text",
            "timestamp": str(int(datetime.now(UTC).timestamp())),
            "text": {"body": text},
        },
    }


@pytest.mark.integration
async def test_kapso_webhook_processes_turn_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "webhook_secret_task6_0123456789"
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("KAPSO_API_KEY", "")  # deja el mensaje en outbox_messages sin llamar red
    get_settings.cache_clear()
    settings = get_settings()

    tag = uuid.uuid4().hex[:10]
    conv_ext_id = f"conv_t6_{tag}"
    phone = f"+5917{str(uuid.uuid4().int)[:7]}"
    idem_key = f"idem_t6_{tag}"
    payload = _kapso_payload(conv_ext_id, phone, f"wamid.t6.{tag}", "hola")
    raw = json.dumps(payload).encode("utf-8")
    sig = compute_kapso_signature(raw, secret)

    app = create_app(settings)
    app.state.webhook_arm_client = _FakeArm()
    claude = Claude(texto("¡Hola! ¿Qué producto busca?"))
    app.state.webhook_model_gateway = claude
    client = TestClient(app)

    try:
        r1 = client.post(
            "/webhooks/kapso",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig,
                "X-Idempotency-Key": idem_key,
            },
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "accepted"

        # Mismo mensaje dos veces -> duplicate, no genera segunda respuesta
        r2 = client.post(
            "/webhooks/kapso",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig,
                "X-Idempotency-Key": idem_key,
            },
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                SELECT id, customer_id FROM conversations
                WHERE tenant_id = %s AND external_conversation_id = %s
                """,
                (settings.nova_default_tenant_id, conv_ext_id),
            )
            conv = await cur.fetchone()
            assert conv is not None
            conv_db_id = int(conv["id"])

            await cur.execute(
                """
                SELECT id, payload_json, status FROM outbox_messages
                WHERE tenant_id = %s AND conversation_id = %s
                """,
                (settings.nova_default_tenant_id, conv_db_id),
            )
            outbox_rows = await cur.fetchall()
            assert len(outbox_rows) == 1
            assert "Ferretería Piloto" in str(outbox_rows[0]["payload_json"])
            assert claude.vueltas == 1
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id, customer_id FROM conversations WHERE external_conversation_id = %s",
                (conv_ext_id,),
            )
            c = await cur.fetchone()
            if c:
                await cur.execute(
                    "DELETE FROM outbox_messages WHERE conversation_id = %s", (c["id"],)
                )
                await cur.execute(
                    "DELETE FROM inbox_messages WHERE conversation_id = %s", (c["id"],)
                )
                await cur.execute(
                    "DELETE FROM turn_traces WHERE conversation_id = %s", (str(c["id"]),)
                )
                await cur.execute("DELETE FROM conversations WHERE id = %s", (c["id"],))
                await cur.execute("DELETE FROM customers WHERE id = %s", (c["customer_id"],))
            await cur.execute(
                "DELETE FROM webhook_idempotency WHERE idempotency_key = %s", (idem_key,)
            )
            await conn.commit()
        get_settings.cache_clear()


@pytest.mark.integration
async def test_recover_pending_inbox_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "webhook_secret_t6_rec_0123456789"
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("KAPSO_API_KEY", "")
    get_settings.cache_clear()
    settings = get_settings()

    tag = uuid.uuid4().hex[:10]
    conv_ext_id = f"conv_t6_rec_{tag}"
    phone = f"+5917{str(uuid.uuid4().int)[:7]}"
    idem_key = f"idem_t6_rec_{tag}"
    payload = _kapso_payload(conv_ext_id, phone, f"wamid.t6rec.{tag}", "cual es el horario?")
    raw = json.dumps(payload).encode("utf-8")
    sig = compute_kapso_signature(raw, secret)

    app = create_app(settings)
    client = TestClient(app)

    try:
        # Encolar sin procesar (simula caída justo después de persistir en inbox)
        r = client.post(
            "/webhooks/kapso",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig,
                "X-Idempotency-Key": idem_key,
                "X-Sim-Defer-Processing": "1",
            },
        )
        assert r.status_code == 200

        recovered = await recover_pending_inbox_conversations(
            settings,
            tenant_id=settings.nova_default_tenant_id,
            gateway=Claude(  # type: ignore[arg-type]
                herramienta("datos_del_negocio"),
                texto("Atendemos de lunes a sábado, de 8:00 a 18:00."),
            ),
            arm=_FakeArm(),
        )
        assert recovered >= 1

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id FROM conversations WHERE external_conversation_id = %s",
                (conv_ext_id,),
            )
            conv = await cur.fetchone()
            assert conv is not None
            await cur.execute(
                "SELECT payload_json FROM outbox_messages WHERE conversation_id = %s",
                (conv["id"],),
            )
            rows = await cur.fetchall()
            assert len(rows) == 1
            assert "8:00 a 18:00" in str(rows[0]["payload_json"])
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT id, customer_id FROM conversations WHERE external_conversation_id = %s",
                (conv_ext_id,),
            )
            c = await cur.fetchone()
            if c:
                await cur.execute(
                    "DELETE FROM outbox_messages WHERE conversation_id = %s", (c["id"],)
                )
                await cur.execute(
                    "DELETE FROM inbox_messages WHERE conversation_id = %s", (c["id"],)
                )
                await cur.execute(
                    "DELETE FROM turn_traces WHERE conversation_id = %s", (str(c["id"]),)
                )
                await cur.execute("DELETE FROM conversations WHERE id = %s", (c["id"],))
                await cur.execute("DELETE FROM customers WHERE id = %s", (c["customer_id"],))
            await cur.execute(
                "DELETE FROM webhook_idempotency WHERE idempotency_key = %s", (idem_key,)
            )
            await conn.commit()
        get_settings.cache_clear()
