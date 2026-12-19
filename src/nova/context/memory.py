"""Capa 3: Memoria larga con procedencia, expiración, resúmenes y borrado por cliente (Fase 8)."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from pydantic import BaseModel

from nova.memory.privacy import acquire_customer_privacy_fence
from nova.security.pii import mask_pii

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
MemoryCategory = Literal["preference", "address", "context", "commercial_claim"]
MemoryProvenance = Literal["customer_stated", "system_verified", "human_verified"]


class MemoryPolicyError(PermissionError):
    """Violación de política de procedencia de memoria (ej. dato de cliente usado para precios)."""


class CustomerMemoryRecord(BaseModel):
    """Recuerdo persistente con procedencia explícita y bandera de confianza de precios."""

    id: int
    memory_key: str
    memory_value: str
    category: MemoryCategory
    provenance: MemoryProvenance
    trusted_for_pricing: bool
    expires_at: datetime | None = None


class CustomerProfileRecord(BaseModel):
    """Perfil persistente de preferencias del cliente."""

    customer_id: int
    preferred_language: str = "es"
    preferred_delivery_type: str | None = None
    default_zone_code: str | None = None
    default_shipping_address: str | None = None


def format_memories_for_prompt(memories: list[CustomerMemoryRecord]) -> str:
    """Formatea recuerdos para el contexto del LLM marcando su procedencia (§9).

    Cualquier recuerdo dicho por el cliente se etiqueta explícitamente como NO válido
    para precios, descuentos ni políticas.
    """
    if not memories:
        return ""

    lines = ["Contexto de memoria del cliente (respetar procedencia):"]
    for mem in memories:
        if mem.provenance == "customer_stated":
            tag = "dicho_por_cliente (NO válido para precios ni descuentos)"
        elif mem.provenance == "human_verified":
            tag = "verificado_por_humano"
        else:
            tag = "verificado_por_sistema"
        lines.append(f"- [{tag}] {mem.memory_key}: {mem.memory_value}")
    return "\n".join(lines)


class LongTermMemoryService:
    """Gestión de perfil, recuerdos con procedencia/TTL, resúmenes y borrado por cliente."""

    async def upsert_profile(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        preferred_language: str = "es",
        preferred_delivery_type: Literal["delivery", "recojo"] | None = None,
        default_zone_code: str | None = None,
        default_shipping_address: str | None = None,
    ) -> CustomerProfileRecord:
        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO customer_profiles (
                    customer_id, tenant_id, preferred_language,
                    preferred_delivery_type, default_zone_code, default_shipping_address
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (customer_id)
                DO UPDATE SET
                    preferred_language = EXCLUDED.preferred_language,
                    preferred_delivery_type = COALESCE(
                        EXCLUDED.preferred_delivery_type,
                        customer_profiles.preferred_delivery_type
                    ),
                    default_zone_code = COALESCE(
                        EXCLUDED.default_zone_code,
                        customer_profiles.default_zone_code
                    ),
                    default_shipping_address = COALESCE(
                        EXCLUDED.default_shipping_address,
                        customer_profiles.default_shipping_address
                    ),
                    updated_at = NOW()
                RETURNING customer_id, preferred_language, preferred_delivery_type,
                          default_zone_code, default_shipping_address
                """,
                (
                    customer_id,
                    tenant_id,
                    preferred_language,
                    preferred_delivery_type,
                    default_zone_code,
                    default_shipping_address,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
        return CustomerProfileRecord.model_validate(row)

    async def save_memory(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        memory_key: str,
        memory_value: str,
        category: MemoryCategory,
        provenance: MemoryProvenance,
        trusted_for_pricing: bool = False,
        ttl_days: int | None = 90,
        now: datetime | None = None,
    ) -> CustomerMemoryRecord:
        """Guarda un recuerdo con procedencia y expiración.

        Regla innegociable (§9, Fase 8): nada con provenance='customer_stated' puede
        marcarse como trusted_for_pricing=True.
        """
        if provenance == "customer_stated" and trusted_for_pricing:
            raise MemoryPolicyError(
                "Un dato dicho por el cliente (customer_stated) nunca puede alterar precios "
                "ni marcarse como trusted_for_pricing=True."
            )

        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        current_time = now or datetime.now(UTC)
        expires_at = current_time + timedelta(days=ttl_days) if ttl_days is not None else None
        safe_value = mask_pii(memory_value).strip()[:500]

        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO customer_memories (
                    tenant_id, customer_id, memory_key, memory_value,
                    category, provenance, trusted_for_pricing, expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, customer_id, memory_key)
                DO UPDATE SET
                    memory_value = EXCLUDED.memory_value,
                    category = EXCLUDED.category,
                    provenance = EXCLUDED.provenance,
                    trusted_for_pricing = EXCLUDED.trusted_for_pricing,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                RETURNING id, memory_key, memory_value, category, provenance,
                          trusted_for_pricing, expires_at
                """,
                (
                    tenant_id,
                    customer_id,
                    memory_key.strip()[:128],
                    safe_value,
                    category,
                    provenance,
                    trusted_for_pricing,
                    expires_at,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
        return CustomerMemoryRecord.model_validate(row)

    async def get_active_memories(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        now: datetime | None = None,
    ) -> list[CustomerMemoryRecord]:
        """Recupera recuerdos vigentes (no expirados) aislados por (tenant_id, customer_id)."""
        current_time = now or datetime.now(UTC)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, memory_key, memory_value, category, provenance,
                       trusted_for_pricing, expires_at
                FROM customer_memories
                WHERE tenant_id = %s
                  AND customer_id = %s
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at DESC
                """,
                (tenant_id, customer_id, current_time),
            )
            rows = await cur.fetchall()
        return [CustomerMemoryRecord.model_validate(r) for r in rows]

    async def save_conversation_summary(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        summary_text: str,
        conversation_id: int | None = None,
    ) -> int:
        """Persiste un resumen enmascarado de conversación previa para sesiones futuras."""
        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        masked = mask_pii(summary_text).strip()[:2000]
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO conversation_summaries (
                    tenant_id, customer_id, conversation_id, summary_text
                )
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (tenant_id, customer_id, conversation_id, masked),
            )
            row = await cur.fetchone()
            assert row is not None
            return int(row["id"])

    async def get_recent_summaries(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        limit: int = 3,
    ) -> list[str]:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT summary_text
                FROM conversation_summaries
                WHERE tenant_id = %s AND customer_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                (tenant_id, customer_id, limit),
            )
            rows = await cur.fetchall()
        return [str(r["summary_text"]) for r in rows]

    async def purge_expired_memories(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        now: datetime | None = None,
    ) -> int:
        """Elimina recuerdos cuya fecha de expiración ya venció."""
        current_time = now or datetime.now(UTC)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM customer_memories
                WHERE tenant_id = %s AND expires_at IS NOT NULL AND expires_at <= %s
                RETURNING id
                """,
                (tenant_id, current_time),
            )
            deleted = await cur.fetchall()
        return len(deleted)

    async def erase_customer_memory_data(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        requested_by: str = "customer_request",
    ) -> dict[str, int]:
        """Borra perfil, recuerdos y resúmenes a pedido del cliente y registra auditoría (§9)."""
        await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE customers SET privacy_version = privacy_version + 1 "
                "WHERE tenant_id = %s AND id = %s",
                (tenant_id, customer_id),
            )
            if cur.rowcount != 1:
                raise LookupError("Customer not found")
            await cur.execute(
                "UPDATE conversations SET forgotten_before = clock_timestamp() "
                "WHERE tenant_id = %s AND customer_id = %s",
                (tenant_id, customer_id),
            )
            await cur.execute(
                """
                DELETE FROM customer_memories
                WHERE tenant_id = %s AND customer_id = %s
                RETURNING id
                """,
                (tenant_id, customer_id),
            )
            del_memories = len(await cur.fetchall())

            await cur.execute(
                """
                DELETE FROM conversation_summaries
                WHERE tenant_id = %s AND customer_id = %s
                RETURNING id
                """,
                (tenant_id, customer_id),
            )
            del_summaries = len(await cur.fetchall())

            await cur.execute(
                "DELETE FROM conversation_vectors WHERE tenant_id = %s AND customer_id = %s",
                (tenant_id, customer_id),
            )

            # Las decisiones y preguntas se van con su tema.
            await cur.execute(
                "DELETE FROM conversation_events WHERE tenant_id = %s AND conversation_id IN "
                "(SELECT conversation_id FROM conversation_topics "
                "WHERE tenant_id = %s AND customer_id = %s)",
                (tenant_id, tenant_id, customer_id),
            )
            await cur.execute(
                "DELETE FROM conversation_topics WHERE tenant_id = %s AND customer_id = %s",
                (tenant_id, customer_id),
            )

            await cur.execute(
                """
                DELETE FROM customer_profiles
                WHERE tenant_id = %s AND customer_id = %s
                RETURNING customer_id
                """,
                (tenant_id, customer_id),
            )
            del_profiles = len(await cur.fetchall())

            await cur.execute(
                """
                UPDATE customers
                SET display_name = 'Eliminado', updated_at = NOW()
                WHERE tenant_id = %s AND id = %s
                """,
                (tenant_id, customer_id),
            )

            await cur.execute(
                """
                INSERT INTO audit_logs (
                    tenant_id, actor_username, actor_role, action,
                    resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'system', 'erase_customer_memory', 'customer', %s, %s::jsonb)
                """,
                (
                    tenant_id,
                    requested_by,
                    str(customer_id),
                    json.dumps(
                        {
                            "deleted_memories": del_memories,
                            "deleted_summaries": del_summaries,
                            "deleted_profiles": del_profiles,
                        }
                    ),
                ),
            )

        return {
            "deleted_memories": del_memories,
            "deleted_summaries": del_summaries,
            "deleted_profiles": del_profiles,
        }
