"""Receptor de eventos del ARM (Fase 3): avisa al cliente cuando cambia su pedido.

Reglas: leer los bytes crudos ANTES de interpretar el JSON; verificar firma y ventana de 5 minutos;
deduplicar por `X-Arm-Delivery-Id` (el ARM entrega al menos una vez); redactar el mensaje por código
con lo que dice el evento (nunca con el modelo); encolarlo en `outbox_messages` (que ya aplica la
ventana de 24 h y la plantilla de respaldo) y enviarlo en segundo plano. Responde 200 rápido.
"""

import json
import re
from typing import Any, Literal

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from pydantic import BaseModel, ValidationError

from nova.arm.cache import forget_tenant_cache
from nova.channel import repository
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.tenants import settings_for_tenant
from nova.config import get_settings
from nova.execution.choices import interactive_payload
from nova.infra.db import get_db_connection
from nova.memory.store import record_arm_notice
from nova.security.arm_events_auth import verify_arm_event_signature
from nova.security.handoff import resume_conversation_from_handoff, take_handoff

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/arm", tags=["arm-events"])

EventType = Literal[
    "pago_aprobado",
    "pago_rechazado",
    "envio_cotizado",
    "pedido_en_camino",
    "pedido_listo_para_recoger",
    "pedido_entregado",
    "devolucion_aprobada",
    "devolucion_rechazada",
    "pago_envio_aprobado",
    "pago_envio_rechazado",
    "pedido_cancelado",
    "atencion_tomada",
    "atencion_finalizada",
]

# Plantillas aprobadas en Meta/Kapso para cuando la ventana de 24 h está cerrada.
TEMPLATE_BY_EVENT: dict[str, str] = {
    "pago_aprobado": "pago_confirmado",
    "pago_rechazado": "pago_rechazado",
    "envio_cotizado": "envio_cotizado",
    "pedido_en_camino": "pedido_en_camino",
    "pedido_listo_para_recoger": "pedido_listo",
    "pedido_entregado": "pedido_entregado",
    "devolucion_aprobada": "devolucion_aprobada",
    "devolucion_rechazada": "devolucion_rechazada",
    "pago_envio_aprobado": "pago_envio_confirmado",
    "pago_envio_rechazado": "pago_envio_rechazado",
    "pedido_cancelado": "pedido_cancelado",
}


class ArmEvent(BaseModel):
    id: str
    tipo: EventType
    tenantId: str
    pedidoCodigo: str | None = None
    resourceId: str | None = None
    ocurridoEn: str | None = None
    datos: dict[str, Any] = {}


def compose_event_message(event: ArmEvent) -> str:
    """Texto para el cliente, armado por código con los datos del evento."""
    code = event.pedidoCodigo or "tu pedido"
    d = event.datos
    if event.tipo == "pago_aprobado":
        texto = f"¡Tu pago del pedido {code} fue confirmado! Ya lo estamos preparando."
        if d.get("tipoEntrega") == "delivery":
            texto += (
                " Para coordinar el delivery envíame tu ubicación (o dirección) y un teléfono "
                "de contacto."
            )
        return texto
    if event.tipo == "pago_rechazado":
        motivo = str(d.get("motivo") or "").strip()
        extra = f" Motivo: {motivo}." if motivo else ""
        return (
            f"No pudimos validar el comprobante del pedido {code}.{extra} "
            "Por favor envíanos un comprobante nuevo."
        )
    if event.tipo == "envio_cotizado":
        costo = d.get("costoEnvioBs")
        transportista = d.get("transportista")
        monto = (
            f" cuesta Bs {float(costo):.2f}"
            if isinstance(costo, int | float)
            else " ya está cotizado"
        )
        con = f" con {transportista}" if transportista else ""
        return (
            f"El envío de tu pedido {code}{monto}{con}. "
            "¿Lo pagas directo al repartidor o prefieres pagarlo con nosotros?"
        )
    motivo = str(d.get("motivo") or "").strip().rstrip(".")
    razon = f" Motivo: {motivo}." if motivo else ""
    if event.tipo == "pago_envio_aprobado":
        return f"Confirmamos el pago del envío de tu pedido {code}. Vamos a pedir el delivery."
    if event.tipo == "pago_envio_rechazado":
        return (
            f"No pudimos validar el comprobante del envío del pedido {code}.{razon} "
            "Por favor envíanos un comprobante nuevo."
        )
    if event.tipo == "devolucion_rechazada":
        return (
            f"Revisamos tu solicitud de devolución del pedido {code} y no fue aprobada.{razon} "
            "Si quieres hablar con una persona del equipo, dímelo."
        )
    if event.tipo == "pedido_cancelado":
        pago = (
            " Como ya habías enviado un pago, una persona del equipo lo revisará contigo."
            if d.get("hayPago")
            else ""
        )
        return f"Tu pedido {code} fue cancelado por el negocio.{razon}{pago}"
    if event.tipo == "pedido_en_camino":
        return f"Tu pedido {code} va en camino."
    if event.tipo == "pedido_listo_para_recoger":
        return f"Tu pedido {code} ya está listo para recoger en tienda."
    if event.tipo == "pedido_entregado":
        return f"Registramos tu pedido {code} como entregado. ¡Gracias por tu compra!"
    return (
        f"Aprobamos tu solicitud de devolución del pedido {code}. "
        "Una persona del equipo te contactará para coordinar los siguientes pasos."
    )


def template_params(event: ArmEvent) -> list[str]:
    return [event.pedidoCodigo or "-"]


async def _find_conversation(
    conn: repository.AsyncConn, tenant_id: str, resource_id: str
) -> int | None:
    """Conversación más reciente del cliente (`wa:+<dígitos>` o `bsuid:<id>`)."""
    if resource_id.startswith("bsuid:"):
        bsuid = resource_id.split(":", 1)[-1].strip()
        if not bsuid:
            return None
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT c.id
                FROM conversations c
                JOIN customers cu ON cu.id = c.customer_id
                WHERE c.tenant_id = %s
                  AND cu.business_scoped_user_id = %s
                ORDER BY c.last_inbound_at DESC NULLS LAST, c.id DESC
                LIMIT 1
                """,
                (tenant_id, bsuid),
            )
            row = await cur.fetchone()
        return int(row["id"]) if row else None

    digits = (
        re.sub(r"\D", "", resource_id.split(":", 1)[-1]) if resource_id.startswith("wa:") else ""
    )
    if not digits:
        return None
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT c.id
            FROM conversations c
            JOIN customers cu ON cu.id = c.customer_id
            WHERE c.tenant_id = %s
              AND regexp_replace(COALESCE(cu.phone_number, ''), '\\D', '', 'g') = %s
            ORDER BY c.last_inbound_at DESC NULLS LAST, c.id DESC
            LIMIT 1
            """,
            (tenant_id, digits),
        )
        row = await cur.fetchone()
    return int(row["id"]) if row else None


async def _send_pending(tenant_id: str) -> None:
    settings = get_settings()
    if not settings.kapso_api_key.get_secret_value():
        return
    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await dispatch_outbox_batch(
                conn,
                tenant_id=tenant_id,
                adapter=KapsoAdapter(settings_for_tenant(settings, tenant_id)),
                skip_simulated=settings.nova_env == "development",
                commit_each=True,
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - el mensaje queda pendiente en outbox
        logger.error("arm_event_dispatch_failed", error=str(exc))


@router.post("/events", status_code=status.HTTP_200_OK)
async def receive_arm_event(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    settings = getattr(request.app.state, "explicit_settings", None) or get_settings()
    raw_body = await request.body()

    delivery_id = request.headers.get("X-Arm-Delivery-Id", "")
    if not verify_arm_event_signature(
        raw_body,
        signature=request.headers.get("X-Arm-Signature"),
        timestamp=request.headers.get("X-Arm-Timestamp"),
        secret=settings.arm_events_secret.get_secret_value(),
        tolerance_seconds=settings.arm_events_tolerance_seconds,
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        known = ArmEvent.model_validate(payload)
    except ValidationError:
        # Evento de un tipo que este agente aún no conoce: se acepta para que el ARM no reintente.
        tenant = str(payload.get("tenantId", "")) if isinstance(payload, dict) else ""
        if tenant and delivery_id:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await _record(
                    conn, tenant, delivery_id, str(payload.get("tipo", "?")), None, "ignored"
                )
                await conn.commit()
        return {"status": "ignored", "delivery_id": delivery_id}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON") from exc

    if not delivery_id or delivery_id != known.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Delivery id mismatch")

    # Algo cambió en el negocio: lo guardado puede haber quedado viejo.
    await forget_tenant_cache(known.tenantId, settings=settings)

    async with get_db_connection(settings, register_pgvector=False) as conn:
        is_new = await _record(
            conn, known.tenantId, known.id, known.tipo, known.pedidoCodigo, "received"
        )
        if not is_new:
            await conn.commit()
            return {"status": "duplicate", "delivery_id": known.id}

        conversation_id = (
            await _find_conversation(conn, known.tenantId, known.resourceId)
            if known.resourceId
            else None
        )
        if conversation_id is None:
            await _set_outcome(conn, known.tenantId, known.id, "no_conversation")
            await conn.commit()
            return {"status": "no_conversation", "delivery_id": known.id}

        # Estado, auditoría y resultado del evento van en la misma transacción (Agente #10).
        if known.tipo == "atencion_tomada":
            outcome = await take_handoff(
                conn,
                tenant_id=known.tenantId,
                conversation_id=conversation_id,
                actor_username=str(known.datos.get("tomadoPor") or "arm_panel"),
                actor_role="supervisor",
            )
            await _set_outcome(conn, known.tenantId, known.id, outcome)
            await conn.commit()
            return {
                "status": outcome,
                "delivery_id": known.id,
                "conversation_id": conversation_id,
            }

        if known.tipo == "atencion_finalizada":
            resumed = await resume_conversation_from_handoff(
                conn,
                tenant_id=known.tenantId,
                conversation_id=conversation_id,
                actor_username="arm_panel",
                actor_role="supervisor",
            )
            result = "resumed" if resumed else "not_in_handoff"
            await _set_outcome(conn, known.tenantId, known.id, result)
            await conn.commit()
            return {
                "status": result,
                "delivery_id": known.id,
                "conversation_id": conversation_id,
            }

        message = compose_event_message(known)
        mode, content = interactive_payload(message) or ("text", {"text": message})
        outbox_id = await repository.enqueue_outbox_message(
            conn,
            tenant_id=known.tenantId,
            conversation_db_id=conversation_id,
            idempotency_key=f"arm-event:{known.id}",
            delivery_mode=mode,
            payload=content,
            fallback_template_name=TEMPLATE_BY_EVENT[known.tipo],
            fallback_template_params=template_params(known),
        )
        await record_arm_notice(
            conn,
            tenant_id=known.tenantId,
            conversation_id=conversation_id,
            kind=known.tipo,
            order_code=known.pedidoCodigo,
        )
        await _set_outcome(conn, known.tenantId, known.id, "queued")
        await conn.commit()

    background.add_task(_send_pending, known.tenantId)
    return {"status": "queued", "delivery_id": known.id, "outbox_id": outbox_id}


async def _record(
    conn: repository.AsyncConn,
    tenant_id: str,
    delivery_id: str,
    event_type: str,
    order_code: str | None,
    outcome: str,
) -> bool:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO arm_event_deliveries
                (tenant_id, delivery_id, event_type, order_code, outcome)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, delivery_id) DO NOTHING
            RETURNING delivery_id
            """,
            (tenant_id, delivery_id, event_type, order_code, outcome),
        )
        return await cur.fetchone() is not None


async def _set_outcome(
    conn: repository.AsyncConn, tenant_id: str, delivery_id: str, outcome: str
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE arm_event_deliveries SET outcome = %s "
            "WHERE tenant_id = %s AND delivery_id = %s",
            (outcome, tenant_id, delivery_id),
        )
