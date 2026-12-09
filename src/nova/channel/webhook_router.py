"""Capa 1: Endpoint receptor de webhooks de Kapso.

Reglas verificadas (§3):
1. Leer cuerpo crudo en bytes ANTES de parsear JSON.
2. Verificar X-Webhook-Signature (HMAC-SHA256 hex sin prefijo). Firma inválida -> 401.
3. Deduplicar con X-Idempotency-Key en PostgreSQL.
4. Persistir primero en inbox_messages y responder 200 en < 10 s (sin ejecutar el LLM aquí).
"""

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from nova.channel import repository
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.security.webhook_auth import verify_kapso_signature

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/kapso", status_code=status.HTTP_200_OK)
async def receive_kapso_webhook(request: Request) -> dict[str, Any]:
    """Recibe eventos entrantes de Kapso, valida firma, deduplica y persiste en inbox."""
    settings = get_settings()
    raw_body = await request.body()

    signature = request.headers.get("X-Webhook-Signature")
    secret = settings.kapso_webhook_secret.get_secret_value()
    if not verify_kapso_signature(raw_body, signature, secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object",
        )

    idempotency_key = request.headers.get("X-Idempotency-Key") or str(
        payload.get("idempotency_key")
        or payload.get("event_id")
        or (payload.get("message") or {}).get("id")
        or ""
    )
    if not idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing X-Idempotency-Key header",
        )

    tenant_id = settings.nova_default_tenant_id

    async with get_db_connection(settings, register_pgvector=False) as conn:
        is_new = await repository.record_idempotency_key(
            conn,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            channel="whatsapp",
        )
        if not is_new:
            await conn.commit()
            return {"status": "duplicate", "idempotency_key": idempotency_key, "enqueued": 0}

        messages = parse_kapso_webhook(
            payload,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )

        enqueued_ids: list[int] = []
        for msg in messages:
            customer_id = await repository.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=msg.identity,
            )
            conversation_id = await repository.upsert_conversation(
                conn,
                tenant_id=tenant_id,
                customer_id=customer_id,
                channel=msg.channel,
                external_conversation_id=msg.conversation_id,
                last_inbound_at=msg.received_at,
            )
            inbox_id = await repository.insert_inbox_message(
                conn,
                message=msg,
                conversation_db_id=conversation_id,
                customer_db_id=customer_id,
                raw_payload=payload,
            )
            enqueued_ids.append(inbox_id)

        await conn.commit()

    return {
        "status": "accepted",
        "idempotency_key": idempotency_key,
        "enqueued": len(enqueued_ids),
        "inbox_ids": enqueued_ids,
    }
