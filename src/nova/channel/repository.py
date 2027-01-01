"""Capa 1/6: Repositorio PostgreSQL para clientes, conversaciones, idempotencia, inbox y outbox."""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg
import structlog

from nova.channel.models import CustomerIdentity, NormalizedMessage
from nova.channel.splitting import split_payload
from nova.infra.db import tablas_plataforma
from nova.infra.storage import StoredMedia
from nova.ops.observability import emit_operational_alert
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from nova.security.fugas import mensaje_para_enviar, texto_para_enviar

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


def _cliente_lock_key(tenant_id: str, tipo: str, valor: str) -> int:
    """Clave entera de 63 bits para serializar el acceso a un identificador de cliente."""
    raw = f"nova:cliente:{tenant_id}:{tipo}:{valor}".encode()
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False) & 0x7FFF_FFFF_FFFF_FFFF


async def bloquear_identidades(
    conn: AsyncConn,
    *,
    tenant_id: str,
    identities: Sequence[CustomerIdentity],
) -> None:
    """Toma advisory locks ordenados por clave numérica para todos los identificadores del lote."""
    claves: set[int] = set()
    for ident in identities:
        if ident.business_scoped_user_id:
            claves.add(_cliente_lock_key(tenant_id, "bsuid", ident.business_scoped_user_id))
        if ident.phone_number:
            claves.add(_cliente_lock_key(tenant_id, "tel", ident.phone_number))
    if not claves:
        return
    async with conn.cursor() as cur:
        for clave in sorted(claves):
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (clave,))


async def fusionar_clientes(
    conn: AsyncConn,
    *,
    tenant_id: str,
    queda: int,
    se_va: int,
) -> bool:
    """Fusiona la ficha `se_va` (BSUID) dentro de `queda` (teléfono) dentro de la transacción.

    Devuelve False y pospone la fusión si alguna conversación de `se_va` está en un turno activo.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id FROM conversations WHERE tenant_id = %s AND customer_id = %s ORDER BY id",
            (tenant_id, se_va),
        )
        convs_se_va = [int(r["id"]) for r in await cur.fetchall()]

    for conv_id in convs_se_va:
        acquired = await acquire_conversation_turn_lock(
            conn, tenant_id=tenant_id, conversation_id=conv_id, wait=False
        )
        if not acquired:
            logger.info(
                "fusion_pospuesta",
                tenant_id=tenant_id,
                kept_customer_id=queda,
                merged_customer_id=se_va,
                conversation_id=conv_id,
            )
            return False

    async with conn.cursor() as cur:
        primero, segundo = sorted((queda, se_va))
        # NO KEY: un turno de `queda` que ya guardó algo no frena al webhook.
        await cur.execute(
            """
            SELECT id, business_scoped_user_id, phone_number, display_name
            FROM customers
            WHERE tenant_id = %s AND id IN (%s, %s)
            ORDER BY id
            FOR NO KEY UPDATE
            """,
            (tenant_id, primero, segundo),
        )
        filas = {int(r["id"]): r for r in await cur.fetchall()}
        if queda not in filas or se_va not in filas:
            return False
        ficha_queda = filas[queda]
        ficha_se_va = filas[se_va]

        # Límite conocido (3.6): si la ficha BSUID tenía pedidos creados, avisar para revisión.
        await cur.execute(
            """
            SELECT 1
            FROM conversation_events ce
            JOIN conversations c ON c.id = ce.conversation_id
            WHERE ce.tenant_id = %s
              AND c.tenant_id = %s
              AND c.customer_id = %s
              AND ce.kind = 'pedido_creado'
            LIMIT 1
            """,
            (tenant_id, tenant_id, se_va),
        )
        tenia_pedido_bsuid = (await cur.fetchone()) is not None

        for tabla in (
            "conversations",
            "inbox_messages",
            "conversation_topics",
            "conversation_vectors",
            "conversation_summaries",
        ):
            await cur.execute(
                f"UPDATE {tabla} SET customer_id = %s WHERE tenant_id = %s AND customer_id = %s",
                (queda, tenant_id, se_va),
            )

        # customer_memories: conservar la de updated_at más reciente ante claves repetidas.
        await cur.execute(
            """
            DELETE FROM customer_memories q
            USING customer_memories s
            WHERE q.tenant_id = %s
              AND q.customer_id = %s
              AND s.tenant_id = %s
              AND s.customer_id = %s
              AND s.memory_key = q.memory_key
              AND s.updated_at > q.updated_at
            """,
            (tenant_id, queda, tenant_id, se_va),
        )
        await cur.execute(
            """
            DELETE FROM customer_memories s
            USING customer_memories q
            WHERE s.tenant_id = %s
              AND s.customer_id = %s
              AND q.tenant_id = %s
              AND q.customer_id = %s
              AND s.memory_key = q.memory_key
            """,
            (tenant_id, se_va, tenant_id, queda),
        )
        await cur.execute(
            """
            UPDATE customer_memories
            SET customer_id = %s
            WHERE tenant_id = %s AND customer_id = %s
            """,
            (queda, tenant_id, se_va),
        )

        # customer_profiles: conservar el de `queda`; si no tiene, mover el de `se_va`.
        await cur.execute(
            "SELECT 1 FROM customer_profiles WHERE tenant_id = %s AND customer_id = %s",
            (tenant_id, queda),
        )
        if (await cur.fetchone()) is None:
            await cur.execute(
                """
                UPDATE customer_profiles
                SET customer_id = %s
                WHERE tenant_id = %s AND customer_id = %s
                """,
                (queda, tenant_id, se_va),
            )
        else:
            await cur.execute(
                "DELETE FROM customer_profiles WHERE tenant_id = %s AND customer_id = %s",
                (tenant_id, se_va),
            )

        # turn_traces.customer_id es texto sin FK.
        await cur.execute(
            """
            UPDATE turn_traces
            SET customer_id = %s
            WHERE tenant_id = %s AND customer_id = %s
            """,
            (str(queda), tenant_id, str(se_va)),
        )

        # identidad_arm: si solo `se_va` tiene fila, pasarla a `queda`; si ambos, conservar `queda`
        # y emitir alerta `identidad_doble`.
        identidad_doble = False
        if await tablas_plataforma(conn):
            await cur.execute(
                "SELECT customer_id FROM identidad_arm WHERE customer_id IN (%s, %s)",
                (queda, se_va),
            )
            ids_ident = {int(r["customer_id"]) for r in await cur.fetchall()}
            if se_va in ids_ident and queda not in ids_ident:
                await cur.execute(
                    "UPDATE identidad_arm SET customer_id = %s WHERE customer_id = %s",
                    (queda, se_va),
                )
            elif se_va in ids_ident and queda in ids_ident:
                identidad_doble = True
                await cur.execute("DELETE FROM identidad_arm WHERE customer_id = %s", (se_va,))

        # Borrar `se_va` antes de copiar su BSUID a `queda` para no chocar con el índice único.
        await cur.execute(
            "DELETE FROM customers WHERE tenant_id = %s AND id = %s",
            (tenant_id, se_va),
        )

        nuevo_bsuid = (
            ficha_queda["business_scoped_user_id"] or ficha_se_va["business_scoped_user_id"]
        )
        nombre_queda = ficha_queda["display_name"]
        nombre_se_va = ficha_se_va["display_name"]
        if nombre_queda:
            nuevo_nombre = nombre_queda
        elif nombre_se_va and nombre_se_va != "Eliminado":
            nuevo_nombre = nombre_se_va
        else:
            nuevo_nombre = nombre_queda

        await cur.execute(
            """
            UPDATE customers
            SET business_scoped_user_id = %s,
                display_name = %s,
                updated_at = NOW()
            WHERE tenant_id = %s AND id = %s
            """,
            (nuevo_bsuid, nuevo_nombre, tenant_id, queda),
        )

        await cur.execute(
            """
            INSERT INTO audit_logs (
                tenant_id, actor_username, actor_role, action,
                resource_type, resource_id, details_json
            )
            VALUES (%s, 'system', 'system', 'customer_merged', 'customer', %s, %s::jsonb)
            """,
            (
                tenant_id,
                str(queda),
                json.dumps({"kept_customer_id": queda, "merged_customer_id": se_va}),
            ),
        )

    if tenia_pedido_bsuid:
        await emit_operational_alert(
            conn,
            tenant_id=tenant_id,
            severity="warning",
            alert_type="customer_merged_with_bsuid_orders",
            message=(
                "Se fusionó una ficha BSUID que tenía pedidos previos; "
                "revisar visibilidad en el ARM."
            ),
            details={"kept_customer_id": queda, "merged_customer_id": se_va},
        )
    if identidad_doble:
        await emit_operational_alert(
            conn,
            tenant_id=tenant_id,
            severity="warning",
            alert_type="identidad_doble",
            message=(
                "Al fusionar dos fichas de cliente ambas tenían identidad en el ARM; "
                "se conservó la de la ficha principal."
            ),
            details={"kept_customer_id": queda, "merged_customer_id": se_va},
        )

    return True


async def upsert_customer(
    conn: AsyncConn,
    *,
    tenant_id: str,
    identity: CustomerIdentity,
) -> int:
    """Resuelve o crea un cliente por BSUID o teléfono y fusiona dos fichas si corresponden."""
    _ = identity.canonical_key  # Valida que exista al menos uno de los dos identificadores
    await bloquear_identidades(conn, tenant_id=tenant_id, identities=[identity])

    async with conn.cursor() as cur:
        by_bsuid: dict[str, Any] | None = None
        by_phone: dict[str, Any] | None = None

        if identity.business_scoped_user_id:
            await cur.execute(
                """
                SELECT id, business_scoped_user_id, phone_number, display_name
                FROM customers
                WHERE tenant_id = %s AND business_scoped_user_id = %s
                """,
                (tenant_id, identity.business_scoped_user_id),
            )
            by_bsuid = await cur.fetchone()

        if identity.phone_number:
            await cur.execute(
                """
                SELECT id, business_scoped_user_id, phone_number, display_name
                FROM customers
                WHERE tenant_id = %s AND phone_number = %s
                """,
                (tenant_id, identity.phone_number),
            )
            by_phone = await cur.fetchone()

        # Caso: dos fichas distintas encontradas (una por BSUID y otra por teléfono).
        if (
            by_bsuid is not None
            and by_phone is not None
            and int(by_bsuid["id"]) != int(by_phone["id"])
        ):
            if by_bsuid["phone_number"] is None and by_phone["business_scoped_user_id"] is None:
                queda_id = int(by_phone["id"])
                se_va_id = int(by_bsuid["id"])
                fusionado = await fusionar_clientes(
                    conn, tenant_id=tenant_id, queda=queda_id, se_va=se_va_id
                )
                if fusionado and identity.display_name and not by_phone["display_name"]:
                    await cur.execute(
                        """
                        UPDATE customers
                        SET display_name = %s, updated_at = NOW()
                        WHERE tenant_id = %s AND id = %s AND display_name IS NULL
                        """,
                        (identity.display_name, tenant_id, queda_id),
                    )
                return queda_id

            logger.warning(
                "cliente_identidad_en_conflicto",
                tenant_id=tenant_id,
                bsuid_customer_id=int(by_bsuid["id"]),
                phone_customer_id=int(by_phone["id"]),
            )
            return int(by_bsuid["id"])

        existing = by_bsuid or by_phone
        if existing is not None:
            customer_id = int(existing["id"])
            if (
                identity.business_scoped_user_id
                and existing["business_scoped_user_id"]
                and existing["business_scoped_user_id"] != identity.business_scoped_user_id
            ):
                logger.warning(
                    "cliente_identidad_en_conflicto",
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    campo="bsuid",
                )
            if (
                identity.phone_number
                and existing["phone_number"]
                and existing["phone_number"] != identity.phone_number
            ):
                logger.warning(
                    "cliente_identidad_en_conflicto",
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    campo="phone",
                )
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
    author_role: str = "agent",
    author_name: str | None = None,
) -> int | None:
    """Encola un mensaje saliente en outbox_messages con garantía de idempotencia."""
    # Antes de guardar y de partir: el panel y el historial ven lo mismo que el cliente.
    payload = mensaje_para_enviar(payload)
    fallback_template_params = [texto_para_enviar(p) for p in fallback_template_params or []]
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
                author_role=author_role,
                author_name=author_name,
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
                author_role,
                author_name,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, 'pending')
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
                author_role,
                author_name,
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
        return int(row["id"])


async def known_inbound_ids(
    conn: AsyncConn, *, tenant_id: str, external_ids: list[str]
) -> set[str]:
    """Cuáles de esos mensajes de WhatsApp ya están guardados."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT external_message_id FROM inbox_messages "
            "WHERE tenant_id = %s AND external_message_id = ANY(%s)",
            (tenant_id, external_ids),
        )
        return {str(row["external_message_id"]) for row in await cur.fetchall()}


async def discard_wait_notices(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> None:
    """Ya hay respuesta: la demora o el recordatorio que no alcanzaron a salir no se mandan."""
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE outbox_messages SET status = 'failed', last_error = 'aviso ya innecesario' "
            "WHERE tenant_id = %s AND conversation_id = %s AND status = 'pending' "
            "AND payload_json->>'aviso' IN ('espera', 'seguimiento')",
            (tenant_id, conversation_id),
        )


async def fetch_pending_inbox_batch(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_db_id: int,
) -> list[dict[str, Any]]:
    """Obtiene y bloquea los mensajes pendientes de una conversación en orden cronológico."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, conversation_id, customer_id, external_message_id, message_type,
                   text_body, button_reply_id, attachments_json, sequence_number, received_at
            FROM inbox_messages
            WHERE tenant_id = %s AND conversation_id = %s AND status = 'pending'
            ORDER BY received_at ASC, sequence_number ASC NULLS LAST, id ASC
            FOR UPDATE SKIP LOCKED
            """,
            (tenant_id, conversation_db_id),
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
                processed_at = NOW()
            WHERE tenant_id = %s AND id = ANY(%s)
            """,
            (batch_id, tenant_id, message_ids),
        )


def _envio_lock_key(tenant_id: str, conversation_id: int) -> int:
    """Clave entera de 63 bits para serializar envíos de una conversación."""
    raw = f"nova:envio:{tenant_id}:{conversation_id}".encode()
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False) & 0x7FFF_FFFF_FFFF_FFFF


async def fetch_pending_outbox(
    conn: AsyncConn,
    *,
    tenant_id: str,
    limit: int = 20,
    only_ids: list[int] | None = None,
    conversation_id: int | None = None,
    skip_simulated: bool = False,
) -> list[dict[str, Any]]:
    """Lista candidatos pendientes de envío junto con last_inbound_at y destinatario."""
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
              -- Nada se adelanta a un mensaje anterior que espera reintento.
              AND NOT EXISTS (
                  SELECT 1 FROM outbox_messages p
                  WHERE p.tenant_id = o.tenant_id AND p.conversation_id = o.conversation_id
                    AND p.status = 'pending' AND p.id < o.id AND p.next_attempt_at > now()
              )
              AND (%s::bigint[] IS NULL OR o.id = ANY(%s::bigint[]))
              AND (%s::bigint IS NULL OR o.conversation_id = %s::bigint)
              -- Un chat del simulador nunca sale por el WhatsApp real.
              AND NOT (%s AND EXISTS (
                  SELECT 1 FROM sim_messages s
                  WHERE s.tenant_id = o.tenant_id AND s.chat_id = c.external_conversation_id
              ))
            ORDER BY o.created_at ASC, o.id ASC
            LIMIT %s
            """,
            (
                tenant_id,
                only_ids,
                only_ids,
                conversation_id,
                conversation_id,
                skip_simulated,
                limit,
            ),
        )
        return list(await cur.fetchall())


async def reservar_envio(
    conn: AsyncConn,
    *,
    tenant_id: str,
    outbox_id: int,
    conversation_id: int,
) -> bool:
    """Toma el bloqueo de envío de la conversación y reserva la fila si sigue elegible."""
    lock_key = _envio_lock_key(tenant_id, conversation_id)
    async with conn.cursor() as cur:
        await cur.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (lock_key,))
        locked = await cur.fetchone()
        if not locked or not locked["acquired"]:
            return False
        await cur.execute(
            """
            SELECT o.id
            FROM outbox_messages o
            WHERE o.tenant_id = %s
              AND o.id = %s
              AND o.conversation_id = %s
              AND o.status = 'pending'
              AND (o.next_attempt_at IS NULL OR o.next_attempt_at <= now())
              AND NOT EXISTS (
                  SELECT 1 FROM outbox_messages p
                  WHERE p.tenant_id = o.tenant_id
                    AND p.conversation_id = o.conversation_id
                    AND p.status = 'pending'
                    AND p.id < o.id
                    AND p.next_attempt_at > now()
              )
            FOR UPDATE SKIP LOCKED
            """,
            (tenant_id, outbox_id, conversation_id),
        )
        return (await cur.fetchone()) is not None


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
                sent_at = NOW()
            WHERE tenant_id = %s AND id = %s
            """,
            (external_message_id, tenant_id, outbox_id),
        )
