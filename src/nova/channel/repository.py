"""Capa 1/6: Repositorio PostgreSQL para clientes, conversaciones, idempotencia, inbox y outbox."""

import json
from datetime import datetime
from typing import Any

import psycopg
import structlog

from nova.channel.models import CustomerIdentity, NormalizedMessage
from nova.channel.splitting import split_payload
from nova.infra.storage import StoredMedia

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
logger = structlog.get_logger(__name__)


async def record_idempotency_key(
    conn: AsyncConn,
    *,
    tenant_id: str,
    idempotency_key: str,
    channel: str = "whatsapp",
) -> bool:
    """Registra una clave de idempotencia. Devuelve True si es nueva, False si es duplicada."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO webhook_idempotency (tenant_id, idempotency_key, channel)
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
            RETURNING id
            """,
            (tenant_id, idempotency_key, channel),
        )
        row = await cur.fetchone()
        return row is not None


async def upsert_customer(
    conn: AsyncConn,
    *,
    tenant_id: str,
    identity: CustomerIdentity,
) -> int:
    """Resuelve o crea un cliente por BSUID o teléfono y une ambos si llegan después (H8)."""
    _ = identity.canonical_key  # Valida que exista al menos uno de los dos identificadores

    async with conn.cursor() as cur:
        existing: dict[str, Any] | None = None

        if identity.business_scoped_user_id:
            await cur.execute(
                """
                SELECT id, business_scoped_user_id, phone_number, display_name
                FROM customers
                WHERE tenant_id = %s AND business_scoped_user_id = %s
                """,
                (tenant_id, identity.business_scoped_user_id),
            )
            existing = await cur.fetchone()

        if existing is None and identity.phone_number:
            await cur.execute(
                """
                SELECT id, business_scoped_user_id, phone_number, display_name
                FROM customers
                WHERE tenant_id = %s AND phone_number = %s
                """,
                (tenant_id, identity.phone_number),
            )
            existing = await cur.fetchone()

        if existing is not None:
            customer_id = int(existing["id"])
            new_bsuid = existing["business_scoped_user_id"] or identity.business_scoped_user_id
            new_phone = existing["phone_number"] or identity.phone_number
            new_name = identity.display_name or existing["display_name"]
            if (
                new_bsuid != existing["business_scoped_user_id"]
                or new_phone != existing["phone_number"]
                or new_name != existing["display_name"]
            ):
                await cur.execute(
                    """
                    UPDATE customers
                    SET business_scoped_user_id = %s,
                        phone_number = %s,
                        display_name = %s,
                        updated_at = NOW()
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (new_bsuid, new_phone, new_name, customer_id, tenant_id),
                )
            return customer_id

        await cur.execute(
            """
            INSERT INTO customers (tenant_id, business_scoped_user_id, phone_number, display_name)
            VALUES (%s, %s, %s, %s)
            RETURNING id
            """,
            (
                tenant_id,
                identity.business_scoped_user_id,
                identity.phone_number,
                identity.display_name,
            ),
        )
        created = await cur.fetchone()
        assert created is not None
        return int(created["id"])


async def upsert_conversation(
    conn: AsyncConn,
    *,
    tenant_id: str,
    customer_id: int,
    channel: str,
    external_conversation_id: str,
    last_inbound_at: datetime,
) -> int:
    """Crea o actualiza una conversación manteniendo el last_inbound_at más reciente."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO conversations (
                tenant_id, customer_id, channel, external_conversation_id, last_inbound_at
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, channel, external_conversation_id)
            DO UPDATE SET
                last_inbound_at = GREATEST(
                    COALESCE(conversations.last_inbound_at, EXCLUDED.last_inbound_at),
                    EXCLUDED.last_inbound_at
                ),
                updated_at = NOW()
            RETURNING id
            """,
            (tenant_id, customer_id, channel, external_conversation_id, last_inbound_at),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row["id"])


async def insert_inbox_message(
    conn: AsyncConn,
    *,
    message: NormalizedMessage,
    conversation_db_id: int,
    customer_db_id: int,
    raw_payload: dict[str, Any],
) -> int:
    """Guarda un mensaje normalizado en la bandeja de entrada (estado pending)."""
    attachments_json = json.dumps([a.model_dump(mode="json") for a in message.attachments])
    raw_json = json.dumps(raw_payload)

    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO inbox_messages (
                tenant_id,
                conversation_id,
                customer_id,
                channel,
                external_message_id,
                idempotency_key,
                message_type,
                text_body,
                button_reply_id,
                attachments_json,
                raw_payload,
                sequence_number,
                received_at,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, 'pending')
            RETURNING id
            """,
            (
                message.tenant_id,
                conversation_db_id,
                customer_db_id,
                message.channel,
                message.external_message_id,
                message.idempotency_key,
                message.message_type,
                message.text,
                message.button_reply_id,
                attachments_json,
                raw_json,
                message.sequence_number,
                message.received_at,
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row["id"])


async def enqueue_outbox_message(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_db_id: int,
    idempotency_key: str,
    delivery_mode: str,
    payload: dict[str, Any],
    channel: str = "whatsapp",
    fallback_template_name: str | None = None,
    fallback_template_params: list[str] | None = None,
) -> int | None:
    """Encola un mensaje saliente en outbox_messages con garantía de idempotencia."""
    parts = split_payload(delivery_mode, payload)
    if len(parts) > 1:
        ids = [
            await enqueue_outbox_message(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conversation_db_id,
                idempotency_key=f"{idempotency_key}:{number}",
                delivery_mode=mode,
                payload=part,
                channel=channel,
                fallback_template_name=fallback_template_name,
                fallback_template_params=fallback_template_params,
            )
            for number, (mode, part) in enumerate(parts, start=1)
        ]
        return ids[0]
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO outbox_messages (
                tenant_id,
                conversation_id,
                channel,
                idempotency_key,
                delivery_mode,
                payload_json,
                fallback_template_name,
                fallback_template_params,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, 'pending')
            ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
            RETURNING id
            """,
            (
                tenant_id,
                conversation_db_id,
                channel,
                idempotency_key,
                delivery_mode,
                json.dumps(payload),
                fallback_template_name,
                json.dumps(fallback_template_params) if fallback_template_params else None,
            ),
        )
        row = await cur.fetchone()
        return int(row["id"]) if row is not None else None


async def save_media_record(
    conn: AsyncConn,
    *,
    tenant_id: str,
    inbox_message_id: int,
    stored: StoredMedia,
) -> int:
    """Registra en Postgres un archivo multimedia ya guardado en almacenamiento privado."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO media_files (
                tenant_id,
                inbox_message_id,
                storage_backend,
                storage_key,
                mime_type,
                size_bytes,
                sha256_hex,
                original_filename
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                tenant_id,
                inbox_message_id,
                stored.storage_backend,
                stored.storage_key,
                stored.mime_type,
                stored.size_bytes,
                stored.sha256_hex,
                stored.original_filename,
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        await cur.execute(
            """
            DELETE FROM provisional_media_files
            WHERE tenant_id = %s AND storage_backend = %s AND storage_key = %s
            """,
            (tenant_id, stored.storage_backend, stored.storage_key),
        )
        return int(row["id"])


async def register_provisional_media(
    conn: AsyncConn,
    *,
    tenant_id: str,
    stored: StoredMedia,
    lease_seconds: float,
) -> None:
    """Track a downloaded object until its media_files reference commits."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO provisional_media_files
                (tenant_id, storage_backend, storage_key, lease_expires_at)
            VALUES (%s, %s, %s, clock_timestamp() + make_interval(secs => %s))
            ON CONFLICT (tenant_id, storage_backend, storage_key)
            DO UPDATE SET lease_expires_at = GREATEST(
                provisional_media_files.lease_expires_at,
                EXCLUDED.lease_expires_at
            )
            """,
            (tenant_id, stored.storage_backend, stored.storage_key, lease_seconds),
        )


async def cleanup_provisional_media(
    conn: AsyncConn,
    *,
    tenant_id: str | None = None,
    grace_hours: int = 24,
    limit: int = 100,
    dry_run: bool = True,
) -> int:
    """Count safe orphan candidates; physical deletion awaits an approved retention policy."""
    if not dry_run:
        raise RuntimeError("Physical media cleanup requires an approved retention policy")
    if grace_hours <= 0:
        raise ValueError("grace_hours must be positive")
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")

    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT count(*)::int AS candidate_count
            FROM (
                SELECT p.tenant_id, p.storage_backend, p.storage_key
                FROM provisional_media_files p
                WHERE (%s::text IS NULL OR p.tenant_id = %s)
                  AND p.created_at <= clock_timestamp() - make_interval(hours => %s)
                  AND p.lease_expires_at <= clock_timestamp()
                  AND NOT EXISTS (
                      SELECT 1 FROM media_files m
                      WHERE m.tenant_id = p.tenant_id
                        AND m.storage_backend = p.storage_backend
                        AND m.storage_key = p.storage_key
                  )
                ORDER BY p.created_at, p.tenant_id
                LIMIT %s
            ) candidates
            """,
            (tenant_id, tenant_id, grace_hours, limit),
        )
        row = await cur.fetchone()
    count = int(row["candidate_count"]) if row else 0
    logger.info("provisional_media_gc_candidates", count=count, dry_run=True)
    return count


async def fetch_pending_inbox_batch(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_db_id: int,
    claimed_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Obtiene y bloquea los mensajes por atender de una conversación en orden cronológico.

    Incluye los tomados para este intento (`processing`) y los que llegaron después.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, conversation_id, customer_id, external_message_id, message_type,
                   text_body, button_reply_id, attachments_json, sequence_number, received_at
            FROM inbox_messages
            WHERE tenant_id = %s AND conversation_id = %s
              AND status IN ('pending', 'processing')
              AND (next_attempt_at IS NULL OR next_attempt_at <= now())
              AND (%s::bigint[] IS NULL OR (id = ANY(%s::bigint[]) AND status = 'processing'))
            ORDER BY received_at ASC, sequence_number ASC NULLS LAST, id ASC
            FOR UPDATE SKIP LOCKED
            """,
            (tenant_id, conversation_db_id, claimed_ids, claimed_ids),
        )
        return list(await cur.fetchall())


async def mark_inbox_processed(
    conn: AsyncConn,
    *,
    tenant_id: str,
    message_ids: list[int],
    batch_id: str,
) -> None:
    """Marca un lote de mensajes de bandeja de entrada como procesados."""
    if not message_ids:
        return
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE inbox_messages
            SET status = 'processed',
                batch_id = %s,
                processed_at = NOW(),
                lease_expires_at = NULL,
                next_attempt_at = NULL
            WHERE tenant_id = %s AND id = ANY(%s)
            """,
            (batch_id, tenant_id, message_ids),
        )


async def fetch_pending_outbox(
    conn: AsyncConn,
    *,
    tenant_id: str,
    limit: int = 20,
    only_ids: list[int] | None = None,
    skip_simulated: bool = False,
) -> list[dict[str, Any]]:
    """Obtiene mensajes pendientes de envío junto con last_inbound_at y destinatario."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
                o.id,
                o.conversation_id,
                o.delivery_mode,
                o.payload_json,
                o.fallback_template_name,
                o.fallback_template_params,
                o.attempts,
                c.last_inbound_at,
                c.external_conversation_id,
                cu.phone_number,
                cu.business_scoped_user_id
            FROM outbox_messages o
            JOIN conversations c ON c.id = o.conversation_id
            JOIN customers cu ON cu.id = c.customer_id
            WHERE o.tenant_id = %s AND o.status = 'pending'
              AND (o.next_attempt_at IS NULL OR o.next_attempt_at <= now())
              -- Nada se adelanta a un mensaje anterior de la misma conversación que sigue
              -- pendiente (aunque espere reintento o lo tenga tomado otro proceso) o en envío.
              AND NOT EXISTS (
                  SELECT 1 FROM outbox_messages p
                  WHERE p.tenant_id = o.tenant_id AND p.conversation_id = o.conversation_id
                    AND p.status IN ('pending', 'sending') AND p.id < o.id
              )
              AND (%s::bigint[] IS NULL OR o.id = ANY(%s::bigint[]))
              -- Un chat del simulador nunca sale por el WhatsApp real.
              AND NOT (%s AND EXISTS (
                  SELECT 1 FROM sim_messages s
                  WHERE s.tenant_id = o.tenant_id AND s.chat_id = c.external_conversation_id
              ))
            ORDER BY o.created_at ASC, o.id ASC
            LIMIT %s
            FOR UPDATE OF o SKIP LOCKED
            """,
            (tenant_id, only_ids, only_ids, skip_simulated, limit),
        )
        return list(await cur.fetchall())


async def mark_outbox_sending(conn: AsyncConn, *, tenant_id: str, outbox_id: int) -> bool:
    """Antes de llamar al proveedor: si el proceso cae a mitad, el envío queda como dudoso.

    Devuelve False si otro proceso ya lo tomó (solo se toma un mensaje aún pendiente).
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE outbox_messages SET status = 'sending', sending_started_at = now() "
            "WHERE tenant_id = %s AND id = %s AND status = 'pending'",
            (tenant_id, outbox_id),
        )
        return bool(cur.rowcount)


async def mark_outbox_sent(
    conn: AsyncConn,
    *,
    tenant_id: str,
    outbox_id: int,
    external_message_id: str,
) -> None:
    """Marca un mensaje de outbox como enviado."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE outbox_messages
            SET status = 'sent',
                external_message_id = %s,
                attempts = attempts + 1,
                last_error = NULL,
                sending_started_at = NULL,
                sent_at = NOW()
            WHERE tenant_id = %s AND id = %s
            """,
            (external_message_id, tenant_id, outbox_id),
        )
