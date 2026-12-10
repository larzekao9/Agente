"""Pruebas de integración de Fase 6: handoff con resumen enmascarado y silencio total de Nova."""

import uuid
from datetime import UTC, datetime

import pytest

from nova.channel import repository as channel_repo
from nova.channel.dispatcher import process_conversation_inbox
from nova.channel.models import CustomerIdentity, NormalizedMessage
from nova.config import get_settings
from nova.execution.payments_service import PanelAuthorizationError
from nova.infra.db import get_db_connection
from nova.security.handoff import (
    escalate_conversation_to_human,
    is_conversation_in_handoff,
    resume_conversation_from_handoff,
)


@pytest.mark.integration
async def test_phase6_handoff_silences_nova_until_human_resumes() -> None:
    """Verifica RF-14: tras handoff, Nova deja de responder hasta que un humano reactive."""
    settings = get_settings()
    tenant_id = f"tenant_ho_{uuid.uuid4().hex[:8]}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)",
                    (tenant_id, "Handoff Test Tenant"),
                )

            customer_id = await channel_repo.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(business_scoped_user_id=f"u_ho_{tenant_id}"),
            )
            conv_id = await channel_repo.upsert_conversation(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                channel="whatsapp",
                external_conversation_id=f"conv_ho_{tenant_id}",
                last_inbound_at=datetime.now(UTC),
            )

            # 1. Escalar conversación a humano con PII en historial -> resumen queda enmascarado
            summary = await escalate_conversation_to_human(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_id,
                customer_id=customer_id,
                reason="Cliente tocó botón Hablar con persona en paso de pago",
                trigger="button:btn_human",
                recent_messages=["Mi correo es cliente@dominio.com y quiero ayuda con mi pago"],
                active_order_code="PED-HO-1",
            )
            assert "cliente@dominio.com" not in summary.recent_messages_masked[0]
            assert "c***@dominio.com" in summary.recent_messages_masked[0]
            assert await is_conversation_in_handoff(
                conn, tenant_id=tenant_id, conversation_id=conv_id
            )

            # 2. Llega un nuevo mensaje del cliente mientras está en handoff
            msg_1 = NormalizedMessage(
                tenant_id=tenant_id,
                external_message_id=f"wamid.ho.1.{tenant_id}",
                conversation_id=f"conv_ho_{tenant_id}",
                idempotency_key=f"idem.ho.1.{tenant_id}",
                identity=CustomerIdentity(business_scoped_user_id=f"u_ho_{tenant_id}"),
                text="¿Hola, hay alguien ahí?",
                received_at=datetime.now(UTC),
            )
            await channel_repo.insert_inbox_message(
                conn,
                message=msg_1,
                conversation_db_id=conv_id,
                customer_db_id=customer_id,
                raw_payload={"text": msg_1.text},
            )

            # Procesar inbox -> Nova NO responde (outbox_id is None)
            outbox_while_handoff = await process_conversation_inbox(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_id,
            )
            assert outbox_while_handoff is None

            # 3. Un viewer no puede reactivar la conversación
            with pytest.raises(PanelAuthorizationError):
                await resume_conversation_from_handoff(
                    conn,
                    tenant_id=tenant_id,
                    conversation_id=conv_id,
                    actor_username="juan_viewer",
                    actor_role="viewer",
                )

            # 4. Un supervisor reactiva la conversación -> Nova vuelve a responder normalmente
            await resume_conversation_from_handoff(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_id,
                actor_username="ana_supervisor",
                actor_role="supervisor",
            )
            assert not await is_conversation_in_handoff(
                conn, tenant_id=tenant_id, conversation_id=conv_id
            )

            msg_2 = NormalizedMessage(
                tenant_id=tenant_id,
                external_message_id=f"wamid.ho.2.{tenant_id}",
                conversation_id=f"conv_ho_{tenant_id}",
                idempotency_key=f"idem.ho.2.{tenant_id}",
                identity=CustomerIdentity(business_scoped_user_id=f"u_ho_{tenant_id}"),
                text="Gracias, ahora quiero ver el catálogo",
                received_at=datetime.now(UTC),
            )
            await channel_repo.insert_inbox_message(
                conn,
                message=msg_2,
                conversation_db_id=conv_id,
                customer_db_id=customer_id,
                raw_payload={"text": msg_2.text},
            )
            outbox_after_resume = await process_conversation_inbox(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_id,
            )
            assert outbox_after_resume is not None
            await conn.commit()
        finally:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM outbox_messages WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM inbox_messages WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM conversations WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
