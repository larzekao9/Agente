"""Capa 1: Endpoint receptor de webhooks de Kapso.

Reglas verificadas (§3):
1. Leer cuerpo crudo en bytes ANTES de parsear JSON.
2. Verificar X-Webhook-Signature (HMAC-SHA256 hex sin prefijo). Firma inválida -> 401.
3. Deduplicar con X-Idempotency-Key en PostgreSQL.
4. Persistir primero en inbox_messages y responder 200 en < 10 s (sin ejecutar el LLM aquí).
"""

import json
from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status

from nova.channel import repository
from nova.channel.delivery import apply_status, is_status_event, parse_status
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.channel.tenants import settings_for_tenant, tenant_for_payload
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.turn_service import process_webhook_turn
from nova.security.webhook_auth import verify_kapso_signature

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/kapso", status_code=status.HTTP_200_OK)
async def receive_kapso_webhook(
    request: Request,
    background: BackgroundTasks,
) -> dict[str, Any]:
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
    if not idempotency_key and not is_status_event(
        request.headers.get("X-Webhook-Event", "").strip(), payload
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing X-Idempotency-Key header",
        )

    # Solo desarrollo: el simulador de chat indica con qué negocio del ARM conversa.
    # La firma ya se verificó arriba.
    sim_tenant = request.headers.get("X-Sim-Tenant-Id", "").strip()
    if sim_tenant and settings.nova_env == "development":
        tenant_id = sim_tenant
    else:
        owner = tenant_for_payload(settings, payload)
        if owner is None:
            return {"status": "ignored", "idempotency_key": idempotency_key, "enqueued": 0}
        tenant_id = owner

    event = request.headers.get("X-Webhook-Event", "").strip()
    if is_status_event(event, payload):
        status_update = parse_status(event, payload)
        if status_update is not None:
            external_id, delivery_status, detail = status_update
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await apply_status(
                    conn,
                    tenant_id=tenant_id,
                    external_id=external_id,
                    status=delivery_status,
                    detail=detail,
                )
                await conn.commit()
        return {"status": "status_update", "enqueued": 0}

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
        conversation_ids: list[int] = []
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
            if conversation_id not in conversation_ids:
                conversation_ids.append(conversation_id)

        await conn.commit()

    # El cliente ve ✓✓ azul y «escribiendo…» mientras se arma la respuesta (no aplica al simulador).
    ultimo = next((m.external_message_id for m in reversed(messages) if m.external_message_id), "")
    if ultimo and not sim_tenant and settings.kapso_api_key.get_secret_value():
        background.add_task(_mostrar_escribiendo, tenant_id, ultimo)

    defer_sim = (
        settings.nova_env == "development"
        and request.headers.get("X-Sim-Defer-Processing", "").strip() == "1"
    )
    if not defer_sim:
        custom_gateway = getattr(request.app.state, "webhook_model_gateway", None)
        custom_arm = getattr(request.app.state, "webhook_arm_client", None)
        custom_adapter = getattr(request.app.state, "webhook_channel_adapter", None)
        for conv_db_id in conversation_ids:
            background.add_task(
                process_webhook_turn,
                tenant_id=tenant_id,
                conversation_db_id=conv_db_id,
                gateway=custom_gateway,
                arm=custom_arm,
                adapter=custom_adapter,
            )

    return {
        "status": "accepted",
        "idempotency_key": idempotency_key,
        "enqueued": len(enqueued_ids),
        "inbox_ids": enqueued_ids,
    }


async def _mostrar_escribiendo(tenant_id: str, message_id: str) -> None:
    """Leído + «escribiendo…» en WhatsApp; un error aquí nunca afecta la respuesta."""
    try:
        adapter = KapsoAdapter(settings_for_tenant(get_settings(), tenant_id))
        await adapter.marcar_leido_y_escribiendo(message_id)
    except Exception as exc:  # noqa: BLE001
        logger.info("indicador_escribiendo_fallo", error=str(exc)[:160])
