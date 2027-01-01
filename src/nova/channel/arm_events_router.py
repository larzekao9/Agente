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

from nova.agente import moneda
from nova.arm.cache import forget_tenant_cache
from nova.channel import repository
from nova.channel.aviso_arm import avisar_en_segundo_plano, leer_aviso_sin_riesgo
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.negocios import asegurar_cargado
from nova.channel.tenants import settings_for_tenant
from nova.config import get_settings, omitir_simulados
from nova.execution.choices import interactive_payload
from nova.infra.db import get_db_connection
from nova.memory.store import record_arm_notice
from nova.security.arm_events_auth import verify_arm_event_signature
from nova.security.handoff import mark_handoff_taken, resume_conversation_from_handoff
from nova.security.molestia import marcar_broma, rechazo_por_broma, reiniciar
from nova.texto import normalize

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/arm", tags=["arm-events"])

EventType = Literal[
    "pago_aprobado",
    "pago_rechazado",
    "envio_cotizado",
    "envio_rechazado",
    "delivery_pedido",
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
    "tienda_actualizada",
    "ofertas_actualizadas",
]

# Plantillas aprobadas en Meta/Kapso para cuando la ventana de 24 h está cerrada.
# Nota: `envio_rechazado` debe aprobarse en Meta/Kapso antes de usarla fuera de la ventana de 24 h.
TEMPLATE_BY_EVENT: dict[str, str] = {
    "pago_aprobado": "pago_confirmado",
    "pago_rechazado": "pago_rechazado",
    "envio_cotizado": "envio_cotizado",
    "envio_rechazado": "envio_rechazado",
    "delivery_pedido": "delivery_pedido",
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


def _bs_bo(valor: float) -> str:
    return moneda.escribir(valor)


# Verbos con los que la persona suele escribir el tiempo como frase completa («Sale en 15 min»).
_VERBOS_DE_TIEMPO = {
    "sale", "saldra", "llega", "llegara", "esta", "estara", "demora", "tarda", "sera", "en",
}  # fmt: skip


def _oracion(texto: str) -> str:
    """Texto escrito por la persona del negocio como oración: mayúscula inicial y punto final."""
    limpio = " ".join(texto.split())
    if not limpio:
        return ""
    limpio = limpio[0].upper() + limpio[1:]
    return limpio if limpio[-1] in ".!?" else f"{limpio}."


def _frase_de_tiempo(texto: str) -> str:
    """«unos 15 minutos» → «Tiempo estimado: unos 15 minutos.»; «sale en 15 min», como frase."""
    limpio = " ".join(texto.split()).rstrip(".")
    if not limpio:
        return ""
    primera = normalize(limpio.split()[0])
    if primera in _VERBOS_DE_TIEMPO:
        return _oracion(limpio)
    return f"Tiempo estimado: {limpio}."


def compose_event_message(event: ArmEvent, trato: Literal["usted", "tu"] = "usted") -> str:
    """Texto para el cliente, armado por código con los datos del evento y el trato configurado."""
    tu = trato == "tu"
    su = "tu" if tu else "su"
    code = event.pedidoCodigo or f"{su} pedido"
    d = event.datos
    motivo = str(d.get("motivo") or "").strip().rstrip(".")
    razon = f" Motivo: {motivo}." if motivo else ""

    if event.tipo == "pago_aprobado":
        texto = (
            f"¡{su.capitalize()} pago del pedido {code} fue confirmado! Ya lo estamos preparando."
        )
        if d.get("tipoEntrega") == "delivery":
            # Por WhatsApp su número ya es el contacto (el ARM lo usa): solo falta dónde llevarlo.
            por_whatsapp = (event.resourceId or "").startswith("wa:")
            telefono = "" if por_whatsapp else " y un teléfono de contacto"
            texto += (
                f" Para coordinar el delivery envíame tu ubicación (o dirección){telefono}."
                if tu
                else f" Para coordinar el delivery envíeme su ubicación (o dirección){telefono}."
            )
        return texto
    if event.tipo == "pago_rechazado":
        pedir = (
            "Por favor envíanos un comprobante nuevo."
            if tu
            else "Por favor envíenos un comprobante nuevo."
        )
        return f"No pudimos validar el comprobante del pedido {code}.{razon} {pedir}"
    if event.tipo == "envio_cotizado":
        costo = d.get("costoEnvioBs")
        transportista = str(d.get("transportista") or "").strip()
        monto = (
            f" cuesta {_bs_bo(costo)}" if isinstance(costo, int | float) else " ya está cotizado"
        )
        con = f" con {transportista}" if transportista else ""
        tiempo = _frase_de_tiempo(str(d.get("tiempoEstimado") or ""))
        nota = _oracion(str(d.get("notaTienda") or ""))
        extra_tiempo = f" {tiempo}" if tiempo else ""
        extra_nota = f" {nota}" if nota else ""
        pregunta = (
            "¿Te parece bien? Puedes pagarlo al repartidor o a la tienda, o si prefieres lo "
            "recoges en la tienda sin costo."
            if tu
            else "¿Le parece bien? Puede pagarlo al repartidor o a la tienda, o si prefiere lo "
            "recoge en la tienda sin costo."
        )
        return f"El envío de {su} pedido {code}{monto}{con}.{extra_tiempo}{extra_nota} {pregunta}"
    if event.tipo == "delivery_pedido":
        transportista = str(d.get("transportista") or "").strip()
        con = f" con {transportista}" if transportista else ""
        tiempo = _frase_de_tiempo(str(d.get("tiempoEstimado") or ""))
        costo = d.get("costoEnvioBs")
        if d.get("modalidad") == "directo" and isinstance(costo, int | float) and costo > 0:
            pago = (
                f" Recuerda pagarle {_bs_bo(costo)} al repartidor."
                if tu
                else f" Recuerde pagarle {_bs_bo(costo)} al repartidor."
            )
        elif d.get("modalidad") == "tienda":
            pago = " El envío ya está pagado."
        else:
            pago = ""
        aviso = "Te avisamos" if tu else "Le avisamos"
        return (
            f"Ya pedimos el delivery de {su} pedido {code}{con}.{(' ' + tiempo) if tiempo else ''}"
            f"{pago} {aviso} cuando vaya en camino."
        )
    if event.tipo == "envio_rechazado":
        aviso = "Te avisamos cuando esté listo." if tu else "Le avisamos cuando esté listo."
        return f"Listo, {su} pedido {code} queda para recoger en la tienda. {aviso}"
    if event.tipo == "pago_envio_aprobado":
        return f"Confirmamos el pago del envío de {su} pedido {code}. Vamos a pedir el delivery."
    if event.tipo == "pago_envio_rechazado":
        pedir = (
            "Por favor envíanos un comprobante nuevo."
            if tu
            else "Por favor envíenos un comprobante nuevo."
        )
        return f"No pudimos validar el comprobante del envío del pedido {code}.{razon} {pedir}"
    if event.tipo == "devolucion_rechazada":
        ofrecer = (
            "Si quieres hablar con una persona del equipo, dímelo."
            if tu
            else "Si quiere hablar con una persona del equipo, dígamelo."
        )
        return (
            f"Revisamos {su} solicitud de devolución del pedido {code} y no fue aprobada."
            f"{razon} {ofrecer}"
        )
    if event.tipo == "pedido_cancelado":
        if d.get("hayPago"):
            pago = (
                " Como ya habías enviado un pago, una persona del equipo lo revisará contigo."
                if tu
                else " Como ya había enviado un pago, una persona del equipo lo revisará con usted."
            )
        else:
            pago = ""
        return f"{su.capitalize()} pedido {code} fue cancelado por el negocio.{razon}{pago}"
    if event.tipo == "pedido_en_camino":
        return f"{su.capitalize()} pedido {code} va en camino."
    if event.tipo == "pedido_listo_para_recoger":
        return f"{su.capitalize()} pedido {code} ya está listo para recoger en tienda."
    if event.tipo == "pedido_entregado":
        gracias = "¡Gracias por tu compra!" if tu else "¡Gracias por su compra!"
        return f"Registramos {su} pedido {code} como entregado. {gracias}"
    contacto = (
        "Una persona del equipo te contactará para coordinar los siguientes pasos."
        if tu
        else "Una persona del equipo se pondrá en contacto con usted para coordinar los "
        "siguientes pasos."
    )
    return f"Aprobamos {su} solicitud de devolución del pedido {code}. {contacto}"


def compose_event_payload(
    event: ArmEvent, trato: Literal["usted", "tu"] = "usted"
) -> tuple[str, dict[str, Any]]:
    """Prepara `(delivery_mode, payload)` para outbox; `envio_cotizado` lleva 3 botones fijos."""
    message = compose_event_message(event, trato=trato)
    if event.tipo == "envio_cotizado" and event.pedidoCodigo:
        codigo = event.pedidoCodigo.strip().upper()
        return (
            "buttons",
            {
                "text": message,
                # WhatsApp exige texto en un mensaje con botones: el canal lee `body_text`.
                "body_text": message,
                "buttons": [
                    {"id": f"envio:directo:{codigo}", "title": "Pago al repartidor"},
                    {"id": f"envio:tienda:{codigo}", "title": "Pago a la tienda"},
                    {"id": f"envio:recoger:{codigo}", "title": "Prefiero recoger"},
                ],
            },
        )
    return interactive_payload(message) or ("text", {"text": message})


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


async def _preparar_aviso_bandeja(
    conn: repository.AsyncConn, event: "ArmEvent", conversation_id: int
) -> dict[str, Any] | None:
    """Lee, ya hecho el commit, lo que se le dirá a la bandeja del ARM tras este evento."""
    if not event.resourceId:
        return None
    return await leer_aviso_sin_riesgo(
        conn, tenant_id=event.tenantId, conversation_id=conversation_id
    )


def _avisar_bandeja(event: "ArmEvent", conversation_id: int, datos: dict[str, Any] | None) -> None:
    """Avisa al ARM en segundo plano; sin clave del ARM para el negocio, no hace nada."""
    if datos is None or not event.resourceId:
        return
    from nova.orchestration.turn_service import build_default_arm  # evita import circular

    arm = build_default_arm(get_settings(), event.tenantId)
    if arm is None:
        return
    avisar_en_segundo_plano(
        arm,
        tenant_id=event.tenantId,
        conversation_id=conversation_id,
        resource_id=event.resourceId,
        datos=datos,
    )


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
                skip_simulated=omitir_simulados(settings),
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - el mensaje queda pendiente en outbox
        logger.error("arm_event_dispatch_failed", error=str(exc))


@router.post("/events", status_code=status.HTTP_200_OK)
async def receive_arm_event(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    settings = get_settings()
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
    await asegurar_cargado(settings)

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

    # Eventos de catálogo/negocio sin conversación asociada: solo invalidan caché.
    if known.tipo == "ofertas_actualizadas":
        await forget_tenant_cache(known.tenantId, operation="catalogo", settings=settings)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await _record(conn, known.tenantId, known.id, known.tipo, None, "cache_invalidated")
            await conn.commit()
        return {"status": "cache_invalidated", "delivery_id": known.id}

    if known.tipo == "tienda_actualizada":
        await forget_tenant_cache(known.tenantId, operation="negocio", settings=settings)
        await forget_tenant_cache(known.tenantId, operation="catalogo", settings=settings)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await _record(conn, known.tenantId, known.id, known.tipo, None, "cache_invalidated")
            await conn.commit()
        return {"status": "cache_invalidated", "delivery_id": known.id}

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

        if known.tipo == "atencion_tomada":
            await mark_handoff_taken(
                conn,
                tenant_id=known.tenantId,
                conversation_id=conversation_id,
                actor_username=str(known.datos.get("tomadoPor") or "arm_panel"),
                actor_role="supervisor",
            )
            await _set_outcome(conn, known.tenantId, known.id, "taken")
            await conn.commit()
            aviso = await _preparar_aviso_bandeja(conn, known, conversation_id)
            _avisar_bandeja(known, conversation_id, aviso)
            return {
                "status": "taken",
                "delivery_id": known.id,
                "conversation_id": conversation_id,
            }

        if known.tipo == "atencion_finalizada":
            await resume_conversation_from_handoff(
                conn,
                tenant_id=known.tenantId,
                conversation_id=conversation_id,
                actor_username="arm_panel",
                actor_role="supervisor",
            )
            await _set_outcome(conn, known.tenantId, known.id, "resumed")
            await conn.commit()
            aviso = await _preparar_aviso_bandeja(conn, known, conversation_id)
            _avisar_bandeja(known, conversation_id, aviso)
            return {
                "status": "resumed",
                "delivery_id": known.id,
                "conversation_id": conversation_id,
            }

        if known.tipo == "envio_rechazado" and known.datos.get("origen") == "cliente":
            # El cliente eligió recoger y el agente ya se lo confirmó: no se repite el aviso.
            await record_arm_notice(
                conn,
                tenant_id=known.tenantId,
                conversation_id=conversation_id,
                kind=known.tipo,
                order_code=known.pedidoCodigo,
            )
            await _set_outcome(conn, known.tenantId, known.id, "already_told")
            await conn.commit()
            return {"status": "already_told", "delivery_id": known.id}

        if known.tipo == "pago_aprobado":
            await reiniciar(conn, tenant_id=known.tenantId, conversation_id=conversation_id)
        elif known.tipo == "pago_rechazado" and rechazo_por_broma(
            str(known.datos.get("motivo") or "")
        ):
            await marcar_broma(conn, tenant_id=known.tenantId, conversation_id=conversation_id)

        moneda.usar_la_de(known.tenantId)
        trato = settings_for_tenant(settings, known.tenantId).agent_trato
        mode, content = compose_event_payload(known, trato=trato)
        outbox_id = await repository.enqueue_outbox_message(
            conn,
            tenant_id=known.tenantId,
            conversation_db_id=conversation_id,
            idempotency_key=f"arm-event:{known.id}",
            delivery_mode=mode,
            payload=content,
            fallback_template_name=TEMPLATE_BY_EVENT[known.tipo],
            fallback_template_params=template_params(known),
            author_role="system",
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
        aviso = await _preparar_aviso_bandeja(conn, known, conversation_id)

    _avisar_bandeja(known, conversation_id, aviso)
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
