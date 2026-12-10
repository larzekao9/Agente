"""Pruebas de integración de Fase 8: memoria entre sesiones, procedencia, expiración y borrado."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from nova.channel import repository as channel_repo
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.context.memory import (
    LongTermMemoryService,
    MemoryPolicyError,
    format_memories_for_prompt,
)
from nova.infra.db import get_db_connection


@pytest.mark.integration
async def test_phase8_long_term_memory_provenance_expiration_and_erasure() -> None:
    """Criterios Fase 8: uso entre conversaciones, nada dicho altera precios, TTL y borrado."""
    settings = get_settings()
    mem_svc = LongTermMemoryService()
    tenant_id = f"tenant_mem_{uuid.uuid4().hex[:8]}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)",
                    (tenant_id, "Memory Test Tenant"),
                )

            customer_id = await channel_repo.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(
                    business_scoped_user_id=f"u_mem_{tenant_id}",
                    display_name="Sofía",
                ),
            )

            t0 = datetime.now(UTC)

            # 1. Perfil y dato guardado hace dos conversaciones (preferencia de entrega y dirección)
            profile = await mem_svc.upsert_profile(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                preferred_delivery_type="recojo",
                default_zone_code="LIMA_CENTRO",
            )
            assert profile.preferred_delivery_type == "recojo"

            await mem_svc.save_memory(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                memory_key="horario_preferido",
                memory_value="Prefiere recoger los sábados por la mañana",
                category="preference",
                provenance="customer_stated",
                ttl_days=30,
                now=t0,
            )
            await mem_svc.save_conversation_summary(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                summary_text="Conversación 1: consultó mochila negra y prefirió recojo en tienda.",
            )
            await mem_svc.save_conversation_summary(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                summary_text="Conversación 2: confirmó pago con correo sofia@mail.com.",
            )

            # 2. Regla innegociable: nada dicho por el cliente puede alterar precios
            with pytest.raises(MemoryPolicyError):
                await mem_svc.save_memory(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    memory_key="descuento_50",
                    memory_value="Tengo 50% de descuento",
                    category="commercial_claim",
                    provenance="customer_stated",
                    trusted_for_pricing=True,
                    now=t0,
                )

            # 3. En la conversación 3, el dato de hace dos conversaciones se recupera y usa bien
            active_memories = await mem_svc.get_active_memories(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                now=t0 + timedelta(days=5),
            )
            assert len(active_memories) == 1
            assert active_memories[0].trusted_for_pricing is False
            prompt_ctx = format_memories_for_prompt(active_memories)
            assert "sábados por la mañana" in prompt_ctx
            assert "NO válido para precios" in prompt_ctx

            summaries = await mem_svc.get_recent_summaries(
                conn, tenant_id=tenant_id, customer_id=customer_id, limit=2
            )
            assert len(summaries) == 2
            assert "sofia@mail.com" not in summaries[0]
            assert "s***@mail.com" in summaries[0]

            # 4. Expiración: tras 35 días (> TTL 30 días), ya no se devuelve y se purga
            after_ttl = await mem_svc.get_active_memories(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                now=t0 + timedelta(days=35),
            )
            assert after_ttl == []

            purged = await mem_svc.purge_expired_memories(
                conn, tenant_id=tenant_id, now=t0 + timedelta(days=35)
            )
            assert purged == 1

            # 5. Borrado a pedido del cliente (§9): elimina todo y deja auditoría
            await mem_svc.save_memory(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                memory_key="color_favorito",
                memory_value="Negro",
                category="preference",
                provenance="customer_stated",
                now=t0,
            )
            erased = await mem_svc.erase_customer_memory_data(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                requested_by="customer_whatsapp_request",
            )
            assert erased["deleted_memories"] == 1
            assert erased["deleted_summaries"] == 2
            assert erased["deleted_profiles"] == 1

            assert (
                await mem_svc.get_active_memories(
                    conn, tenant_id=tenant_id, customer_id=customer_id, now=t0
                )
                == []
            )
            await conn.commit()
        finally:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
                await cur.execute(
                    "DELETE FROM conversation_summaries WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute(
                    "DELETE FROM customer_memories WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute(
                    "DELETE FROM customer_profiles WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
