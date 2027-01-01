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
from nova.channel.aviso_arm import avisar_en_segundo_plano, leer_aviso_sin_riesgo
from nova.channel.delivery import apply_status, is_status_event, parse_status
from nova.channel.eco_dueno import (
    es_eco_dueno,
    es_history_sync,
    registrar_respuesta_del_dueno,
)
from nova.channel.entrada import guardar_entrantes
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.channel.kapso_plataforma import KapsoPlataformaError, procesar_evento_proyecto
from nova.channel.negocios import asegurar_cargado, recargar_si_toca
from nova.channel.tenants import settings_for_tenant, tenant_for_payload
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.turn_service import build_default_arm, process_webhook_turn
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

    await asegurar_cargado(settings)

    # Solo desarrollo: el simulador de chat indica con qué negocio del ARM conversa.
    # La firma ya se verificó arriba.
    sim_tenant = request.headers.get("X-Sim-Tenant-Id", "").strip()
    if sim_tenant and settings.nova_env == "development":
        tenant_id = sim_tenant
    else:
        owner = tenant_for_payload(settings, payload)
        if owner is None:
            await recargar_si_toca(settings)
            owner = tenant_for_payload(settings, payload)
        if owner is None:
            return {"status": "ignored", "idempotency_key": idempotency_key, "enqueued": 0}
        tenant_id = owner

    event = request.headers.get("X-Webhook-Event", "").strip()
    if es_history_sync(payload):
        return {"status": "history_ignored", "enqueued": 0}

    if es_eco_dueno(event, payload):
        aviso_arm: dict[str, Any] | None = None
        eco_res: dict[str, Any] | None = None
        async with get_db_connection(settings, register_pgvector=False) as conn:
            eco_res = await registrar_respuesta_del_dueno(
                conn, tenant_id=tenant_id, payload=payload
            )
            await conn.commit()
            if eco_res is not None:
                aviso_arm = await leer_aviso_sin_riesgo(
                    conn, tenant_id=tenant_id, conversation_id=int(eco_res["conversation_id"])
                )
        if eco_res is not None and aviso_arm is not None:
            custom_arm = getattr(request.app.state, "webhook_arm_client", None)
            arm = custom_arm or build_default_arm(settings, tenant_id)
            if arm is not None:
                avisar_en_segundo_plano(
                    arm,
                    tenant_id=tenant_id,
                    conversation_id=int(eco_res["conversation_id"]),
                    resource_id=str(eco_res["resource_id"]),
                    datos=aviso_arm,
                )
        return {"status": "owner_reply", "enqueued": 0}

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

        enqueued_ids, conversation_ids = await guardar_entrantes(
            conn, messages, tenant_id=tenant_id, payload=payload
        )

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
        tenant_cfg = settings_for_tenant(get_settings(), tenant_id)
        if not tenant_cfg.kapso_phone_number_id:
            return
        adapter = KapsoAdapter(tenant_cfg)
        await adapter.marcar_leido_y_escribiendo(message_id)
    except Exception as exc:  # noqa: BLE001
        logger.info("indicador_escribiendo_fallo", error=str(exc)[:160])


@router.post("/kapso/proyecto", status_code=status.HTTP_200_OK)
async def receive_kapso_proyecto_webhook(request: Request) -> dict[str, Any]:
    """Recibe eventos de proyecto de Kapso (conexión/desconexión de números, 4.3)."""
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
    event = (
        request.headers.get("X-Webhook-Event", "").strip()
        or str(payload.get("event") or payload.get("type") or "").strip()
    )
    http_client = getattr(request.app.state, "kapso_plataforma_client", None)
    try:
        return await procesar_evento_proyecto(
            settings, event=event, payload=payload, http_client=http_client
        )
    except KapsoPlataformaError as exc:
        raise HTTPException(
            status_code=exc.status_code or status.HTTP_502_BAD_GATEWAY, detail=str(exc)
        ) from exc
