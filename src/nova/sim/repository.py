"""Repositorio PostgreSQL para chats, mensajes, estados y depuración del simulador."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from nova.security.window_policy import decide_delivery_mode

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]


def _serialize_sim_row(row: dict[str, Any]) -> dict[str, Any]:
    created = row.get("created_at")
    return {
        "id": int(row["id"]),
        "tenant_id": str(row["tenant_id"]),
        "chat_id": str(row["chat_id"]),
        "customer_phone": row.get("customer_phone"),
        "customer_bsuid": row.get("customer_bsuid"),
        "customer_name": str(row.get("customer_name") or "Cliente Simulado"),
        "direction": str(row["direction"]),
        "sender_role": str(row["sender_role"]),
        "message_type": str(row["message_type"]),
        "external_message_id": str(row["external_message_id"]),
        "idempotency_key": row.get("idempotency_key"),
        "text_body": row.get("text_body"),
        "payload": row.get("payload_json") or {},
        "delivery_status": str(row["delivery_status"]),
        "trace_id": row.get("trace_id"),
        "created_at": created.isoformat() if isinstance(created, datetime) else str(created),
    }


async def ensure_tenant(conn: AsyncConn, *, tenant_id: str, name: str) -> None:
    """Registra el negocio del ARM en `tenants` si aún no existe (la base lo exige por FK)."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO tenants (tenant_id, name)
            VALUES (%s, %s)
            ON CONFLICT (tenant_id) DO NOTHING
            """,
            (tenant_id, name),
        )


async def insert_sim_message(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
    direction: str,
    sender_role: str,
    message_type: str,
    external_message_id: str,
    text_body: str | None = None,
    payload: dict[str, Any] | None = None,
    customer_phone: str | None = None,
    customer_bsuid: str | None = None,
    customer_name: str = "Cliente Simulado",
    idempotency_key: str | None = None,
    delivery_status: str = "sent",
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Inserta un mensaje en sim_messages y devuelve su representación serializable."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO sim_messages (
                tenant_id, chat_id, customer_phone, customer_bsuid, customer_name,
                direction, sender_role, message_type, external_message_id,
                idempotency_key, text_body, payload_json, delivery_status, trace_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
            RETURNING *
            """,
            (
                tenant_id,
                chat_id,
                customer_phone,
                customer_bsuid,
                customer_name,
                direction,
                sender_role,
                message_type,
                external_message_id,
                idempotency_key,
                text_body,
                json.dumps(payload or {}),
                delivery_status,
                trace_id,
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        return _serialize_sim_row(row)


async def list_sim_messages(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Lista los mensajes de un chat simulado en orden cronológico."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT *
            FROM sim_messages
            WHERE tenant_id = %s AND chat_id = %s
            ORDER BY created_at ASC, id ASC
            LIMIT %s
            """,
            (tenant_id, chat_id, limit),
        )
        rows = await cur.fetchall()
    return [_serialize_sim_row(r) for r in rows]


async def list_sim_chats(
    conn: AsyncConn,
    *,
    tenant_id: str,
) -> list[dict[str, Any]]:
    """Lista los hilos simulados existentes con su último mensaje y metadatos de cliente."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT DISTINCT ON (chat_id)
                chat_id,
                customer_phone,
                customer_bsuid,
                customer_name,
                text_body AS last_text,
                message_type AS last_type,
                created_at AS last_at
            FROM sim_messages
            WHERE tenant_id = %s
            ORDER BY chat_id, id DESC
            """,
            (tenant_id,),
        )
        rows = await cur.fetchall()

    chats: list[dict[str, Any]] = []
    for r in rows:
        last_at = r.get("last_at")
        chats.append(
            {
                "chat_id": str(r["chat_id"]),
                "customer_phone": r.get("customer_phone"),
                "customer_bsuid": r.get("customer_bsuid"),
                "customer_name": str(r.get("customer_name") or r["chat_id"]),
                "last_text": r.get("last_text") or f"[{r.get('last_type', 'mensaje')}]",
                "last_at": last_at.isoformat() if isinstance(last_at, datetime) else str(last_at),
            }
        )
    chats.sort(key=lambda c: str(c["last_at"]), reverse=True)
    return chats


async def update_sim_message_status(
    conn: AsyncConn,
    *,
    tenant_id: str,
    message_id: int,
    delivery_status: str,
    trace_id: str | None = None,
) -> dict[str, Any] | None:
    """Actualiza el estado de entrega (sent/delivered/read/deleted) o trace_id."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE sim_messages
            SET delivery_status = %s,
                trace_id = COALESCE(%s, trace_id)
            WHERE tenant_id = %s AND id = %s
            RETURNING *
            """,
            (delivery_status, trace_id, tenant_id, message_id),
        )
        row = await cur.fetchone()
    return _serialize_sim_row(row) if row is not None else None


async def soft_delete_sim_message(
    conn: AsyncConn,
    *,
    tenant_id: str,
    message_id: int,
) -> dict[str, Any] | None:
    """Marca un mensaje como 'Se eliminó este mensaje' (§3.1)."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE sim_messages
            SET delivery_status = 'deleted',
                text_body = 'Se eliminó este mensaje'
            WHERE tenant_id = %s AND id = %s
            RETURNING *
            """,
            (tenant_id, message_id),
        )
        row = await cur.fetchone()
    return _serialize_sim_row(row) if row is not None else None


async def reset_sim_chat_memory(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
) -> dict[str, Any]:
    """Borra toda la memoria, estado del grafo, historial y mensajes de un chat simulado.

    Deja al cliente como si entrara por primera vez de cero (sin recuerdos, temas,
    decisiones, preguntas pendientes, vectores, resúmenes, checkpoints ni mensajes).
    """
    from nova.context.memory import LongTermMemoryService
    from nova.orchestration.graph import make_thread_id

    conversation_deleted = False
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, customer_id
            FROM conversations
            WHERE tenant_id = %s AND external_conversation_id = %s
            """,
            (tenant_id, chat_id),
        )
        conv = await cur.fetchone()

    if conv is not None:
        conv_id = int(conv["id"])
        customer_id = int(conv["customer_id"])
        thread_id = make_thread_id(tenant_id, conv_id)

        await LongTermMemoryService().erase_customer_memory_data(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            requested_by="sim_reset",
        )

        async with conn.cursor() as cur:
            # Limpiar checkpointer de LangGraph si las tablas existen
            for tbl in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                await cur.execute("SELECT to_regclass(%s) AS reg", (f"public.{tbl}",))
                exists = await cur.fetchone()
                if exists and exists.get("reg"):
                    await cur.execute(
                        f"DELETE FROM {tbl} WHERE thread_id = %s",  # noqa: S608
                        (thread_id,),
                    )

            await cur.execute(
                "DELETE FROM outbox_messages WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, conv_id),
            )
            await cur.execute(
                "DELETE FROM inbox_messages WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, conv_id),
            )
            await cur.execute(
                "DELETE FROM turn_traces WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, str(conv_id)),
            )
            await cur.execute(
                "DELETE FROM audit_logs WHERE tenant_id = %s AND resource_id = %s",
                (tenant_id, str(conv_id)),
            )
            await cur.execute(
                "DELETE FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conv_id),
            )
        conversation_deleted = True

    async with conn.cursor() as cur:
        await cur.execute(
            "DELETE FROM sim_messages WHERE tenant_id = %s AND chat_id = %s",
            (tenant_id, chat_id),
        )
        sim_deleted = cur.rowcount

    return {
        "chat_id": chat_id,
        "conversation_deleted": conversation_deleted,
        "sim_messages_deleted": max(0, int(sim_deleted or 0)),
    }


async def apply_sim_reaction(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
    target_external_id: str,
    emoji: str,
) -> dict[str, Any] | None:
    """Agrega o quita una reacción con emoji sobre un mensaje del chat simulado."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT * FROM sim_messages
            WHERE tenant_id = %s AND chat_id = %s AND external_message_id = %s
            ORDER BY id DESC
            LIMIT 1
            FOR UPDATE
            """,
            (tenant_id, chat_id, target_external_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None

        payload = dict(row.get("payload_json") or {})
        reactions: list[str] = list(payload.get("sim_reactions") or [])
        if emoji:
            if emoji not in reactions:
                reactions.append(emoji)
        else:
            reactions = []
        payload["sim_reactions"] = reactions

        await cur.execute(
            """
            UPDATE sim_messages
            SET payload_json = %s::jsonb
            WHERE id = %s
            RETURNING *
            """,
            (json.dumps(payload), int(row["id"])),
        )
        updated = await cur.fetchone()
    return _serialize_sim_row(updated) if updated is not None else None


async def resolve_chat_for_recipient(
    conn: AsyncConn,
    *,
    tenant_id: str,
    recipient: str,
) -> tuple[str, str | None, str | None, str]:
    """Busca el chat_id más reciente asociado a un teléfono, BSUID o chat_id destinatario."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT chat_id, customer_phone, customer_bsuid, customer_name
            FROM sim_messages
            WHERE tenant_id = %s
              AND (customer_phone = %s OR customer_bsuid = %s OR chat_id = %s)
            ORDER BY id DESC
            LIMIT 1
            """,
            (tenant_id, recipient, recipient, recipient),
        )
        row = await cur.fetchone()

    if row is not None:
        return (
            str(row["chat_id"]),
            row.get("customer_phone"),
            row.get("customer_bsuid"),
            str(row.get("customer_name") or "Cliente Simulado"),
        )
    return (recipient, recipient, None, "Cliente Simulado")


async def set_conversation_last_inbound(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
    last_inbound_at: datetime,
) -> dict[str, Any] | None:
    """Fija last_inbound_at de la conversación para simular ventana de 24 h abierta/cerrada."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET last_inbound_at = %s,
                updated_at = NOW()
            WHERE tenant_id = %s AND external_conversation_id = %s
            RETURNING id, status, last_inbound_at
            """,
            (last_inbound_at, tenant_id, chat_id),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    decision = decide_delivery_mode(row["last_inbound_at"], now=datetime.now(UTC))
    return {
        "conversation_db_id": int(row["id"]),
        "status": str(row["status"]),
        "last_inbound_at": row["last_inbound_at"].isoformat(),
        "window_open": not decision.use_template,
        "window_reason": decision.reason,
    }


async def is_recipient_window_closed(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
) -> bool:
    """Comprueba en BD si la ventana de 24 h de la conversación está cerrada."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT last_inbound_at
            FROM conversations
            WHERE tenant_id = %s AND external_conversation_id = %s
            LIMIT 1
            """,
            (tenant_id, chat_id),
        )
        row = await cur.fetchone()
    if row is None:
        return False
    decision = decide_delivery_mode(row.get("last_inbound_at"), now=datetime.now(UTC))
    return decision.use_template


async def get_sim_debug_snapshot(
    conn: AsyncConn,
    *,
    tenant_id: str,
    chat_id: str,
) -> dict[str, Any]:
    """Devuelve estado de conversación, ventana de 24 h, contadores y última traza para el UI."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT c.id, c.customer_id, c.status, c.last_inbound_at,
                   cu.phone_number, cu.business_scoped_user_id, cu.display_name
            FROM conversations c
            JOIN customers cu ON cu.id = c.customer_id
            WHERE c.tenant_id = %s AND c.external_conversation_id = %s
            LIMIT 1
            """,
            (tenant_id, chat_id),
        )
        conv = await cur.fetchone()

        if conv is None:
            return {
                "chat_id": chat_id,
                "exists": False,
                "status": "uninitialized",
                "window_open": False,
                "latest_trace": None,
                "counts": {"inbox": 0, "outbox": 0, "media": 0},
            }

        conv_db_id = int(conv["id"])
        last_in = conv.get("last_inbound_at")
        decision = decide_delivery_mode(last_in, now=datetime.now(UTC))

        await cur.execute(
            """
            SELECT trace_id, turn_number, route, route_source, route_reason,
                   model_tier, model_used, used_fallback, prompt_fingerprint,
                   degradation_mode, handoff_requested, latency_ms,
                   input_masked, output_masked, created_at
            FROM turn_traces
            WHERE tenant_id = %s AND conversation_id = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (tenant_id, str(conv_db_id)),
        )
        trace_row = await cur.fetchone()

        await cur.execute(
            """
            SELECT COUNT(*)::int AS cnt FROM inbox_messages
            WHERE tenant_id = %s AND conversation_id = %s
            """,
            (tenant_id, conv_db_id),
        )
        inbox_cnt = int((await cur.fetchone() or {}).get("cnt", 0))

        await cur.execute(
            """
            SELECT COUNT(*)::int AS cnt FROM outbox_messages
            WHERE tenant_id = %s AND conversation_id = %s
            """,
            (tenant_id, conv_db_id),
        )
        outbox_cnt = int((await cur.fetchone() or {}).get("cnt", 0))

        await cur.execute(
            """
            SELECT COUNT(*)::int AS cnt
            FROM media_files mf
            JOIN inbox_messages im ON im.id = mf.inbox_message_id
            WHERE mf.tenant_id = %s AND im.conversation_id = %s
            """,
            (tenant_id, conv_db_id),
        )
        media_cnt = int((await cur.fetchone() or {}).get("cnt", 0))

    trace_dict: dict[str, Any] | None = None
    if trace_row is not None:
        trace_dict = dict(trace_row)
        tc = trace_dict.get("created_at")
        if isinstance(tc, datetime):
            trace_dict["created_at"] = tc.isoformat()

    return {
        "chat_id": chat_id,
        "exists": True,
        "conversation_db_id": conv_db_id,
        "customer_db_id": int(conv["customer_id"]),
        "status": str(conv["status"]),
        "customer_phone": conv.get("phone_number"),
        "customer_bsuid": conv.get("business_scoped_user_id"),
        "customer_name": conv.get("display_name"),
        "last_inbound_at": last_in.isoformat() if isinstance(last_in, datetime) else None,
        "window_open": not decision.use_template,
        "window_reason": decision.reason,
        "latest_trace": trace_dict,
        "counts": {
            "inbox": inbox_cnt,
            "outbox": outbox_cnt,
            "media": media_cnt,
        },
    }


async def list_sim_turns(
    conn: AsyncConn, *, tenant_id: str, chat_id: str, limit: int = 30
) -> list[dict[str, Any]]:
    """Lo que pasó de verdad en el chat: turnos de Nova y avisos del ARM, del más nuevo."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id FROM conversations WHERE tenant_id = %s AND external_conversation_id = %s",
            (tenant_id, chat_id),
        )
        conv = await cur.fetchone()
        if conv is None:
            return []
        conv_id = int(conv["id"])
        await cur.execute(
            """
            SELECT trace_id, route, route_source, route_reason, model_used, used_fallback,
                   degradation_mode, handoff_requested, latency_ms, prompt_tokens,
                   completion_tokens, input_masked, output_masked, steps_json, created_at
            FROM turn_traces
            WHERE tenant_id = %s AND conversation_id = %s
            ORDER BY id DESC LIMIT %s
            """,
            (tenant_id, str(conv_id), limit),
        )
        traces = [dict(row) for row in await cur.fetchall()]
        await cur.execute(
            """
            SELECT o.id, o.idempotency_key, o.status, o.attempts, o.last_error,
                   o.delivery_mode, o.payload_json, o.created_at, o.sent_at,
                   o.delivered_at, o.read_at, a.event_type, a.order_code
            FROM outbox_messages o
            LEFT JOIN arm_event_deliveries a
              ON a.tenant_id = o.tenant_id AND o.idempotency_key = 'arm-event:' || a.delivery_id
            WHERE o.tenant_id = %s AND o.conversation_id = %s
            ORDER BY o.id DESC LIMIT %s
            """,
            (tenant_id, conv_id, limit * 2),
        )
        outbox = [dict(row) for row in await cur.fetchall()]

    def _delivery(row: dict[str, Any]) -> dict[str, Any]:
        keys = ("status", "attempts", "last_error", "delivery_mode")
        times = ("sent_at", "delivered_at", "read_at")
        return {
            **{k: row.get(k) for k in keys},
            **{k: row[k].isoformat() if row.get(k) else None for k in times},
        }

    replies = sorted(
        (r for r in outbox if not str(r["idempotency_key"]).startswith("arm-event:")),
        key=lambda r: r["id"],
    )
    items: list[dict[str, Any]] = []
    newer = None  # created_at del turno siguiente
    for trace in traces:
        at = trace["created_at"]
        sent = next(
            (
                r
                for r in replies
                if r["created_at"] >= at - timedelta(seconds=5)
                and (newer is None or r["created_at"] < newer - timedelta(seconds=5))
            ),
            None,
        )
        newer = at
        items.append(
            {
                **trace,
                "kind": "turno",
                "created_at": at.isoformat(),
                "steps_json": trace.get("steps_json") or [],
                "delivery": _delivery(sent) if sent else None,
            }
        )
    for row in outbox:
        if str(row["idempotency_key"]).startswith("arm-event:"):
            items.append(
                {
                    "kind": "aviso",
                    "created_at": row["created_at"].isoformat(),
                    "event_type": row.get("event_type"),
                    "order_code": row.get("order_code"),
                    "text": (row.get("payload_json") or {}).get("text"),
                    "delivery": _delivery(row),
                }
            )
    items.sort(key=lambda item: str(item["created_at"]), reverse=True)
    return items


async def pending_sim_notices(conn: AsyncConn, *, tenant_id: str) -> list[int]:
    """Avisos del ARM en cola para chats del simulador."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT o.id
            FROM outbox_messages o
            JOIN conversations c ON c.id = o.conversation_id
            WHERE o.tenant_id = %s AND o.status = 'pending'
              AND o.idempotency_key LIKE 'arm-event:%%'
              AND EXISTS (
                  SELECT 1 FROM sim_messages s
                  WHERE s.tenant_id = o.tenant_id AND s.chat_id = c.external_conversation_id
              )
            """,
            (tenant_id,),
        )
        return [int(row["id"]) for row in await cur.fetchall()]
