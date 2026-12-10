"""Pruebas de integración de Fase 5: operación única, SLA/escalado, panel humano y auditoría."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from nova.channel import repository as channel_repo
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.execution.order_state_machine import OrderStatus
from nova.execution.orders_service import OrderItemRequest, PostgresOrderSystem
from nova.execution.payments_service import DuplicateOperationNumberError, PaymentsService
from nova.execution.receipt_extractor import ExtractedReceipt
from nova.infra.db import get_db_connection
from nova.main import app


@pytest.mark.integration
async def test_phase5_duplicate_receipt_sla_escalation_and_human_panel_approval() -> None:
    """Criterios Fase 5: duplicado rechazado, agente no marca pagado, SLA escala, panel aprueba."""
    settings = get_settings()
    orders_svc = PostgresOrderSystem()
    payments_svc = PaymentsService(orders_svc)
    tenant_id = f"tenant_pay_{uuid.uuid4().hex[:8]}"
    approver_token = f"tok_approver_{uuid.uuid4().hex}"
    viewer_token = f"tok_viewer_{uuid.uuid4().hex}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)",
                    (tenant_id, "Payments Test Tenant"),
                )

            customer_id = await channel_repo.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(
                    business_scoped_user_id=f"u_pay_{tenant_id}",
                    display_name="Lucía",
                ),
            )
            conv_id = await channel_repo.upsert_conversation(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                channel="whatsapp",
                external_conversation_id=f"conv_pay_{tenant_id}",
                last_inbound_at=datetime.now(UTC),
            )

            await orders_svc.upsert_product(
                conn,
                tenant_id=tenant_id,
                sku="AUD-002",
                name="Audífonos Studio",
                unit_price_cents=4500,
                stock_available=10,
            )
            await payments_svc.upsert_payment_method(
                conn,
                tenant_id=tenant_id,
                method_code="YAPE",
                display_name="Yape Oficial",
                account_holder="Nova Store SAC",
                account_number="999888777",
            )
            await payments_svc.create_panel_user(
                conn,
                tenant_id=tenant_id,
                username="maria_approver",
                role="approver",
                raw_token=approver_token,
            )
            await payments_svc.create_panel_user(
                conn,
                tenant_id=tenant_id,
                username="juan_viewer",
                role="viewer",
                raw_token=viewer_token,
            )

            t0 = datetime.now(UTC)
            order_1 = await orders_svc.create_order(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                conversation_id=conv_id,
                items=[OrderItemRequest(sku="AUD-002", quantity=1)],
                delivery_type="recojo",
                idempotency_key=f"ord1_{tenant_id}",
                now=t0,
            )
            await orders_svc.revalidate_and_confirm_for_payment(
                conn,
                tenant_id=tenant_id,
                order_id=order_1.id,
                customer_id=customer_id,
                now=t0,
            )

            # Segundo pedido para probar rechazo de comprobante reutilizado en otro pedido
            order_2 = await orders_svc.create_order(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                conversation_id=conv_id,
                items=[OrderItemRequest(sku="AUD-002", quantity=1)],
                delivery_type="recojo",
                idempotency_key=f"ord2_{tenant_id}",
                now=t0,
            )
            await orders_svc.revalidate_and_confirm_for_payment(
                conn,
                tenant_id=tenant_id,
                order_id=order_2.id,
                customer_id=customer_id,
                now=t0,
            )

            # 1. Nova registra comprobante -> pasa a en_revision (NUNCA a pagado)
            extracted = ExtractedReceipt(
                is_readable=True,
                amount_cents=4500,
                operation_number=f"OP-{tenant_id}",
                recipient_account="999888777",
                payer_name="Lucía",
                receipt_date=t0,
            )
            reg = await payments_svc.register_receipt(
                conn,
                tenant_id=tenant_id,
                order_code=order_1.order_code,
                customer_id=customer_id,
                extracted=extracted,
                payment_method_code="YAPE",
                customer_name="Lucía",
                sla_minutes=30,
                now=t0,
            )
            assert reg.order_status == OrderStatus.EN_REVISION
            assert reg.validation_status == "valid_for_review"
            assert reg.review_status == "pending_review"

            # 2. Mismo número de operación en otro pedido -> rechazado por código/BD
            with pytest.raises(DuplicateOperationNumberError):
                await payments_svc.register_receipt(
                    conn,
                    tenant_id=tenant_id,
                    order_code=order_2.order_code,
                    customer_id=customer_id,
                    extracted=extracted,
                    payment_method_code="YAPE",
                    now=t0 + timedelta(minutes=1),
                )

            # 3. SLA: recordatorio a los 25 min, escalado a los 35 min (H12)
            sweep_rem = await payments_svc.check_payment_sla_and_escalate(
                conn,
                tenant_id=tenant_id,
                reminder_before_minutes=10,
                now=t0 + timedelta(minutes=25),
            )
            assert reg.receipt_id in sweep_rem.reminded_receipt_ids
            assert sweep_rem.escalated_receipt_ids == []

            sweep_esc = await payments_svc.check_payment_sla_and_escalate(
                conn,
                tenant_id=tenant_id,
                reminder_before_minutes=10,
                now=t0 + timedelta(minutes=35),
            )
            assert reg.receipt_id in sweep_esc.escalated_receipt_ids

            # Solicitud de reembolso por encima del límite de USD 50 (H3)
            refund = await payments_svc.request_refund(
                conn,
                tenant_id=tenant_id,
                order_code=order_1.order_code,
                customer_id=customer_id,
                requested_amount_cents=8000,
                reason="Cliente solicita devolución mayor al límite",
            )
            assert refund["status"] == "pending_human_review"
            assert refund["within_policy_limit"] is False

            await conn.commit()

            # 4. Panel HTTP: sin token -> 401; viewer -> 403; approver -> 200 (pagado + auditoría)
            client = TestClient(app)
            assert client.get("/panel/payments/pending").status_code == 401

            pending_resp = client.get(
                "/panel/payments/pending",
                headers={"X-Panel-Token": approver_token},
            )
            assert pending_resp.status_code == 200
            pending_ids = [p["receipt_id"] for p in pending_resp.json()["pending"]]
            assert reg.receipt_id in pending_ids

            viewer_approve = client.post(
                f"/panel/payments/{reg.receipt_id}/approve",
                headers={"X-Panel-Token": viewer_token},
                json={"notes": "Intento sin permiso"},
            )
            assert viewer_approve.status_code == 403

            approver_ok = client.post(
                f"/panel/payments/{reg.receipt_id}/approve",
                headers={"X-Panel-Token": approver_token},
                json={"notes": "Verificado en extracto bancario"},
            )
            assert approver_ok.status_code == 200
            assert approver_ok.json()["order_status"] == "pagado"
            assert approver_ok.json()["reviewed_by"] == "maria_approver"

            # Verificar auditoría y notificación en outbox
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT action, actor_username FROM audit_logs
                    WHERE tenant_id = %s AND resource_id = %s
                    ORDER BY id ASC
                    """,
                    (tenant_id, str(reg.receipt_id)),
                )
                audits = list(await cur.fetchall())
                actions = [str(a["action"]) for a in audits]
                assert "escalate_sla" in actions
                assert "approve_payment" in actions

                await cur.execute(
                    """
                    SELECT fallback_template_name FROM outbox_messages
                    WHERE tenant_id = %s AND conversation_id = %s
                    """,
                    (tenant_id, conv_id),
                )
                outbox_templates = [str(r["fallback_template_name"]) for r in await cur.fetchall()]
                assert "pago_confirmado" in outbox_templates
        finally:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM refund_requests WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM payment_receipts WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM payment_methods WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM panel_users WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM outbox_messages WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM action_events WHERE tenant_id = %s", (tenant_id,))
                await cur.execute(
                    "DELETE FROM order_status_history WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute(
                    "DELETE FROM stock_reservations WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute("DELETE FROM order_items WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM orders WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM products WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM conversations WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
