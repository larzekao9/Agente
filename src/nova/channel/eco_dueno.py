"""Eco del dueño: cuando el negocio responde desde su celular (WhatsApp Business App)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import structlog

from nova.arm.identidad import resolver_resource_id
from nova.channel import repository
from nova.channel.models import CustomerIdentity

logger = structlog.get_logger(__name__)

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
PAUSA_HORAS = 4

_ETIQUETAS_TIPO = {
    "image": "[foto]",
    "audio": "[audio]",
    "video": "[video]",
    "document": "[archivo]",
    "sticker": "[sticker]",
    "location": "[ubicación]",
}


def _kapso_meta(payload: dict[str, Any]) -> dict[str, Any]:
    msg = payload.get("message")
    if not isinstance(msg, dict):
        return {}
    kapso = msg.get("kapso")
    return kapso if isinstance(kapso, dict) else {}


def es_history_sync(payload: dict[str, Any]) -> bool:
    """True si Kapso está sincronizando mensajes viejos al conectar un número."""
    return _kapso_meta(payload).get("origin") == "history_sync"


def es_eco_dueno(event: str, payload: dict[str, Any]) -> bool:
    """True si el dueño contestó desde la app de WhatsApp Business en su celular."""
    kapso = _kapso_meta(payload)
    return (
        event == "whatsapp.message.sent"
        and kapso.get("direction") == "outbound"
        and kapso.get("origin") == "business_app"
    )


def _hora_mensaje(message: dict[str, Any]) -> datetime:
    raw = message.get("timestamp")
    if raw is not None:
        try:
            return datetime.fromtimestamp(float(str(raw)), tz=UTC)
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC)


def _texto_eco(message: dict[str, Any]) -> str:
    msg_type = str(message.get("type") or "text").lower()
    if msg_type == "text":
        text_obj = message.get("text")
        if isinstance(text_obj, dict) and text_obj.get("body"):
            return str(text_obj["body"]).strip()
        if isinstance(text_obj, str) and text_obj.strip():
            return text_obj.strip()
    media = message.get(msg_type)
    if isinstance(media, dict) and media.get("caption"):
        return str(media["caption"]).strip()
    return _ETIQUETAS_TIPO.get(msg_type, f"[{msg_type}]")


async def registrar_respuesta_del_dueno(
    conn: AsyncConn,
    *,
    tenant_id: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Guarda el mensaje enviado desde el celular del negocio y pausa al agente 4 horas."""
    message = payload.get("message")
    conv_obj = payload.get("conversation")
    if not isinstance(message, dict) or not isinstance(conv_obj, dict):
        return None

    # 1. La identidad del cliente sale de `conversation`, NUNCA de `message.from`.
    phone = str(conv_obj.get("phone_number") or "").strip() or None
    bsuid = str(conv_obj.get("business_scoped_user_id") or "").strip() or None
    if not phone and not bsuid:
        logger.warning("eco_dueno_sin_identidad", tenant_id=tenant_id)
        return None

    ext_conv_id = str(
        conv_obj.get("id") or _kapso_meta(payload).get("whatsapp_conversation_id") or phone or bsuid
    )
    ext_msg_id = str(message.get("id") or "")
    hora = _hora_mensaje(message)
    texto = _texto_eco(message)

    identity = CustomerIdentity(
        phone_number=phone,
        business_scoped_user_id=bsuid,
        display_name=str(conv_obj.get("contact_name") or "").strip() or None,
    )
    customer_id = await repository.upsert_customer(conn, tenant_id=tenant_id, identity=identity)

    # 2. Inserción propia en conversations: last_inbound_at queda NULL si es nueva.
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO conversations (
                tenant_id, customer_id, channel, external_conversation_id, last_inbound_at
            )
            VALUES (%s, %s, 'whatsapp', %s, NULL)
            ON CONFLICT (tenant_id, channel, external_conversation_id)
            DO UPDATE SET updated_at = NOW()
            RETURNING id
            """,
            (tenant_id, customer_id, ext_conv_id),
        )
        conv_row = await cur.fetchone()
        assert conv_row is not None
        conversation_id = int(conv_row["id"])

        # 3. Guardar en outbox_messages para que la IA conozca lo que dijo el dueño.
        idem = f"eco:{ext_msg_id or int(hora.timestamp())}"
        await cur.execute(
            """
            INSERT INTO outbox_messages (
                tenant_id, conversation_id, channel, idempotency_key,
                delivery_mode, payload_json, author_role, author_name,
                external_message_id, status, sent_at
            )
            VALUES (%s, %s, 'whatsapp', %s, 'text', %s::jsonb, 'human',
                    'Celular del negocio', %s, 'sent', %s)
            ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
            """,
            (
                tenant_id,
                conversation_id,
                idem,
                json.dumps({"text": texto}),
                ext_msg_id or None,
                hora,
            ),
        )

        # 4. Pausar al agente 4 h desde la hora del mensaje (sin acortar una pausa mayor).
        hasta = hora + timedelta(hours=PAUSA_HORAS)
        await cur.execute(
            """
            INSERT INTO pausas_dueno (conversation_id, tenant_id, hasta)
            VALUES (%s, %s, %s)
            ON CONFLICT (conversation_id)
            DO UPDATE SET
                hasta = GREATEST(pausas_dueno.hasta, EXCLUDED.hasta),
                updated_at = NOW()
            """,
            (conversation_id, tenant_id, hasta),
        )

    resource_id = await resolver_resource_id(
        conn,
        tenant_id=tenant_id,
        customer_id=customer_id,
        phone_number=phone,
        business_scoped_user_id=bsuid,
    )
    return {
        "conversation_id": conversation_id,
        "customer_id": customer_id,
        "resource_id": resource_id,
    }
