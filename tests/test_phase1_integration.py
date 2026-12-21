"""Pruebas de integración de Fase 1 contra PostgreSQL local (webhook, inbox/outbox, 24 h)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nova.channel import repository
from nova.channel.dispatcher import dispatch_outbox_batch, process_conversation_inbox
from nova.channel.models import ChannelSendError, CustomerIdentity, InteractiveButton
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.main import app
from nova.security.webhook_auth import compute_kapso_signature


class FakeChannelAdapter:
    """Adaptador en memoria para probar envío de outbox y fallback 131047."""

    def __init__(self, *, fail_with_131047: bool = False) -> None:
        self.fail_with_131047 = fail_with_131047
        self.sent: list[dict[str, object]] = []

    async def send_text(self, recipient: str, text: str) -> str:
        if self.fail_with_131047:
            raise ChannelSendError("Window closed", error_code="131047", status_code=400)
        self.sent.append({"mode": "text", "recipient": recipient, "text": text})
        return f"wamid.text.{len(self.sent)}"

    async def send_buttons(
        self,
        recipient: str,
        body_text: str,
        buttons: list[InteractiveButton],
        header_image: dict[str, Any] | None = None,
    ) -> str:
        if self.fail_with_131047:
            raise ChannelSendError("Window closed", error_code="131047", status_code=400)
        self.sent.append(
            {
                "mode": "buttons",
                "recipient": recipient,
                "body_text": body_text,
                "buttons": [b.id for b in buttons],
            }
        )
        return f"wamid.btn.{len(self.sent)}"

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "es",
        body_params: list[str] | None = None,
    ) -> str:
        self.sent.append(
            {
                "mode": "template",
                "recipient": recipient,
                "template_name": template_name,
                "language_code": language_code,
                "body_params": body_params,
            }
        )
        return f"wamid.tpl.{len(self.sent)}"


@pytest.mark.integration
async def test_webhook_signature_idempotency_batching_and_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterios de Fase 1: firma inválida 401, duplicado ignorado, agrupación y fallback 131047."""
    secret = "phase1_test_secret"
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", secret)
    get_settings.cache_clear()

    run_tag = uuid.uuid4().hex[:8]
    conv_ext_id = f"conv_test_{run_tag}"
    bsuid = f"bsuid_test_{run_tag}"
    idem_1 = f"idem_{run_tag}_1"
    idem_2 = f"idem_{run_tag}_2"

    payload_1 = {
        "conversation": {"id": conv_ext_id},
        "contact": {"business_scoped_user_id": bsuid, "name": "Cliente Prueba"},
        "message": {
            "id": f"wamid.{run_tag}.1",
            "type": "text",
            "timestamp": str(int(datetime.now(UTC).timestamp())),
            "text": {"body": "Hola Nova"},
        },
    }
    raw_1 = json.dumps(payload_1).encode("utf-8")
    sig_1 = compute_kapso_signature(raw_1, secret)

    client = TestClient(app)

    try:
        # 1. Firma inválida -> 401
        bad_resp = client.post(
            "/webhooks/kapso",
            content=raw_1,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": "0" * 64,
                "X-Idempotency-Key": idem_1,
            },
        )
        assert bad_resp.status_code == 401

        # 2. Mensaje válido -> 200 accepted (se difiere proceso para probar batching manual abajo)
        ok_resp = client.post(
            "/webhooks/kapso",
            content=raw_1,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig_1,
                "X-Idempotency-Key": idem_1,
                "X-Sim-Defer-Processing": "1",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "accepted"
        assert ok_resp.json()["enqueued"] == 1

        # 3. Duplicado con mismo X-Idempotency-Key -> 200 duplicate, sin encolar otro
        dup_resp = client.post(
            "/webhooks/kapso",
            content=raw_1,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig_1,
                "X-Idempotency-Key": idem_1,
            },
        )
        assert dup_resp.status_code == 200
        assert dup_resp.json()["status"] == "duplicate"
        assert dup_resp.json()["enqueued"] == 0

        # 4. Segundo mensaje consecutivo del mismo cliente (ahora aporta teléfono -> une identidad)
        payload_2 = {
            "conversation": {"id": conv_ext_id},
            "contact": {
                "business_scoped_user_id": bsuid,
                "phone_number": f"+51999{run_tag[:6]}",
            },
            "message": {
                "id": f"wamid.{run_tag}.2",
                "type": "text",
                "timestamp": str(int(datetime.now(UTC).timestamp()) + 1),
                "text": {"body": "quiero ver el catálogo"},
            },
        }
        raw_2 = json.dumps(payload_2).encode("utf-8")
        sig_2 = compute_kapso_signature(raw_2, secret)
        ok_resp_2 = client.post(
            "/webhooks/kapso",
            content=raw_2,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig_2,
                "X-Idempotency-Key": idem_2,
                "X-Sim-Defer-Processing": "1",
            },
        )
        assert ok_resp_2.status_code == 200
        assert ok_resp_2.json()["enqueued"] == 1

        # 5. Procesar inbox (agrupa los 2 mensajes en 1 respuesta) y despachar outbox
        settings = get_settings()
        tenant_id = settings.nova_default_tenant_id
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT id, customer_id FROM conversations
                    WHERE tenant_id = %s AND external_conversation_id = %s
                    """,
                    (tenant_id, conv_ext_id),
                )
                conv_row = await cur.fetchone()
                assert conv_row is not None
                conv_db_id = int(conv_row["id"])
                customer_db_id = int(conv_row["customer_id"])

                # Verificar que el cliente unió BSUID y teléfono en una sola fila (H8)
                await cur.execute(
                    "SELECT business_scoped_user_id, phone_number FROM customers WHERE id = %s",
                    (customer_db_id,),
                )
                cust = await cur.fetchone()
                assert cust is not None
                assert cust["business_scoped_user_id"] == bsuid
                assert cust["phone_number"] == f"+51999{run_tag[:6]}"

            outbox_id = await process_conversation_inbox(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_db_id,
            )
            assert outbox_id is not None

            # Despachar con adaptador que simula rechazo 131047 -> debe caer a plantilla
            fake_adapter = FakeChannelAdapter(fail_with_131047=True)
            results = await dispatch_outbox_batch(conn, tenant_id=tenant_id, adapter=fake_adapter)
            await conn.commit()

            assert any(r["outbox_id"] == outbox_id and r["status"] == "sent" for r in results)
            assert len(fake_adapter.sent) == 1
            assert fake_adapter.sent[0]["mode"] == "template"
            assert fake_adapter.sent[0]["template_name"] == "nova_seguimiento_general"

            # 6. Verificar envío fuera de ventana (25 h después) -> directo a plantilla
            outbox_2 = await repository.enqueue_outbox_message(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_db_id,
                idempotency_key=f"expired_test_{run_tag}",
                delivery_mode="text",
                payload={"text": "Recordatorio"},
                fallback_template_name="recordatorio_pago",
                fallback_template_params=["PED-99"],
            )
            assert outbox_2 is not None
            fake_open = FakeChannelAdapter(fail_with_131047=False)
            future_now = datetime.now(UTC) + timedelta(hours=25)
            results_2 = await dispatch_outbox_batch(
                conn,
                tenant_id=tenant_id,
                adapter=fake_open,
                now=future_now,
            )
            await conn.commit()

            assert any(r["outbox_id"] == outbox_2 and r["status"] == "sent" for r in results_2)
            assert fake_open.sent[0]["mode"] == "template"
            assert fake_open.sent[0]["template_name"] == "recordatorio_pago"
    finally:
        # Limpieza de datos de prueba
        settings = get_settings()
        tenant_id = settings.nova_default_tenant_id
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                DELETE FROM outbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (conv_ext_id,),
            )
            await cur.execute(
                """
                DELETE FROM inbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (conv_ext_id,),
            )
            await cur.execute(
                "DELETE FROM conversations WHERE external_conversation_id = %s",
                (conv_ext_id,),
            )
            await cur.execute(
                "DELETE FROM customers WHERE business_scoped_user_id = %s",
                (bsuid,),
            )
            await cur.execute(
                """
                DELETE FROM webhook_idempotency
                WHERE tenant_id = %s AND idempotency_key = ANY(%s)
                """,
                (tenant_id, [idem_1, idem_2]),
            )
            await conn.commit()
        get_settings.cache_clear()


@pytest.mark.integration
async def test_customer_identity_linking_phone_then_bsuid() -> None:
    """Verifica que un cliente creado con teléfono luego se vincula al llegar su BSUID."""
    run_tag = uuid.uuid4().hex[:8]
    phone = f"+51988{run_tag[:6]}"
    bsuid = f"bsuid_link_{run_tag}"
    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            id_1 = await repository.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(phone_number=phone),
            )
            id_2 = await repository.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(business_scoped_user_id=bsuid, phone_number=phone),
            )
            assert id_1 == id_2
            await conn.commit()
        finally:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM customers WHERE phone_number = %s", (phone,))
            await conn.commit()
