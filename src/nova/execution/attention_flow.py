"""Flujo de atención y datos del negocio por código (Tareas 1 y 2).

- Saludos simples sin modelo (conservando `pending_cart` y `pending_action`).
- Horario, dirección/ubicación, formas de pago y QR leídos de `informacionNegocio` del ARM.
- Nunca inventa datos; si falta un campo, dice que no tiene ese dato y ofrece una persona.
"""

from __future__ import annotations

import re
from typing import Any

from nova.arm.client import (
    ARM_UNAVAILABLE_FALLBACK_MESSAGE,
    ArmApiError,
    ArmUnavailableError,
    OrderSystem,
)
from nova.arm.schemas import SalidaInformacionNegocio
from nova.execution.commerce_flow import CommerceOutcome, normalize

FALLBACK_UNRECOGNIZED_REPLY = "¿Buscas un producto, ver tu pedido o hablar con una persona?"
MISSING_DATA_REPLY = "No tengo ese dato cargado. ¿Quieres que te pase con una persona del equipo?"

_GREETING_WORD = (
    r"(?:hola+|buenas?(?:\s+(?:dias?|tardes?|noches?))?|buenos?\s+dias?|"
    r"hey+|hi|saludos|que\s+tal|como\s+estan|como\s+estas)"
)
GREETING_RE = re.compile(rf"^\s*{_GREETING_WORD}(?:[\s,!?.¡¿]+{_GREETING_WORD})*[\s,!?.¡¿]*$")

HOURS_RE = re.compile(
    r"\b(horarios?|a que hora (abren|cierran|atienden)|cuando (abren|atienden)|"
    r"hora de atencion|horas de atencion|estan abiertos|abren hoy|abren los)\b"
)
LOCATION_RE = re.compile(
    r"\b(donde (estan|quedan|queda|se encuentran|ubicados)|ubicacion|"
    r"direccion( de la tienda| del local| de recojo)?|como llegar|mapa)\b"
)
_CUSTOMER_DELIVERY_DATA_RE = re.compile(
    r"https?://|geo:|\b[67]\d{7}\b|\b(mi direccion|mi ubicacion|mi telefono|mi cel|mi celular)\b"
)
PAYMENT_METHODS_RE = re.compile(
    r"\b(como (pago|puedo pagar|se paga)|formas? de pago|metodos? de pago|medios? de pago|"
    r"aceptan (qr|efectivo|transferencia|tarjeta)|con que (puedo )?pagar|"
    r"datos (de|para) (el )?pago|donde (pago|deposito|transfiero)|numero de cuenta)\b"
)
QR_RE = re.compile(r"\b(qr|codigo qr|pasas el qr|pasa el qr|envia(me)? el qr|mandame el qr)\b")


async def _safe_business_info(
    arm: OrderSystem, tenant_id: str
) -> tuple[SalidaInformacionNegocio | None, bool]:
    """Lee `informacionNegocio` del ARM. Devuelve `(info, unavailable)`."""
    getter = getattr(arm, "get_business_info", None)
    if getter is None:
        return None, False
    try:
        info: SalidaInformacionNegocio = await getter(tenant_id=tenant_id)
        return info, False
    except ArmUnavailableError:
        return None, True
    except ArmApiError:
        return None, False


def handle_greeting(
    text: str,
    *,
    business_name: str | None = None,
    pending_cart: dict[str, Any] | None = None,
    pending_action: dict[str, Any] | None = None,
) -> CommerceOutcome:
    """Responde saludos simples por código sin borrar `pending_cart` ni `pending_action`."""
    norm = normalize(text)
    if not norm or not GREETING_RE.match(norm):
        return CommerceOutcome(
            handled=False,
            pending_cart=pending_cart,
            pending_action=pending_action,
        )

    if business_name and business_name.strip():
        saludo = (
            f"¡Hola! Bienvenido a {business_name.strip()}. "
            "¿En qué te puedo ayudar hoy? Puedes consultar productos, armar un pedido, "
            "ver el estado de tu pedido o hablar con una persona."
        )
    else:
        saludo = (
            "¡Hola! ¿En qué te puedo ayudar hoy? Puedes consultar productos, armar un pedido, "
            "ver el estado de tu pedido o hablar con una persona."
        )

    return CommerceOutcome(
        handled=True,
        reply_text=saludo,
        pending_cart=pending_cart,
        pending_action=pending_action,
        action="greeting",
    )


async def handle_business_info_turn(
    arm: OrderSystem,
    *,
    tenant_id: str,
    text: str,
    pending_cart: dict[str, Any] | None = None,
    pending_action: dict[str, Any] | None = None,
) -> CommerceOutcome:
    """Responde horario, ubicación, formas de pago y QR desde `informacionNegocio` del ARM."""
    norm = normalize(text)
    if not norm:
        return CommerceOutcome(
            handled=False, pending_cart=pending_cart, pending_action=pending_action
        )

    # 0) Saludo con nombre real del negocio si el ARM responde
    if GREETING_RE.match(norm):
        info, _ = await _safe_business_info(arm, tenant_id)
        return handle_greeting(
            text,
            business_name=info.nombre if info else None,
            pending_cart=pending_cart,
            pending_action=pending_action,
        )

    wants_qr = bool(QR_RE.search(norm))
    wants_pay = bool(PAYMENT_METHODS_RE.search(norm))
    wants_hours = bool(HOURS_RE.search(norm))
    wants_loc = bool(LOCATION_RE.search(norm)) and not bool(_CUSTOMER_DELIVERY_DATA_RE.search(norm))

    if not (wants_qr or wants_pay or wants_hours or wants_loc):
        return CommerceOutcome(
            handled=False, pending_cart=pending_cart, pending_action=pending_action
        )

    if getattr(arm, "get_business_info", None) is None:
        return CommerceOutcome(
            handled=False, pending_cart=pending_cart, pending_action=pending_action
        )

    info, unavailable = await _safe_business_info(arm, tenant_id)
    if unavailable:
        return CommerceOutcome(
            handled=True,
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
            pending_cart=pending_cart,
            pending_action=pending_action,
            action="arm_unavailable",
        )
    if info is None:
        return CommerceOutcome(
            handled=True,
            reply_text=MISSING_DATA_REPLY,
            pending_cart=pending_cart,
            pending_action=pending_action,
            action="business_info_missing",
        )

    preserve: set[str] = set()
    for m in info.metodosPago:
        if m.detalle.strip():
            preserve.add(m.detalle.strip())

    # 1) Solicitud de QR de cobro
    if wants_qr:
        if info.qr is not None:
            caption = (
                f"Aquí tienes nuestro QR oficial de pago (vigente hasta {info.qr.vigenteHasta})."
            )
            if info.metodosPago:
                qr_det = [m.detalle.strip() for m in info.metodosPago if m.detalle.strip()]
                if qr_det:
                    caption += f"\nDatos: {' · '.join(qr_det)}"
            return CommerceOutcome(
                handled=True,
                reply_text=caption,
                pending_cart=pending_cart,
                pending_action=pending_action,
                preserve_pii_tokens=preserve,
                outbound_image={
                    "mime_type": info.qr.mime,
                    "image_base64": info.qr.base64,
                },
                action="business_qr",
            )
        if info.metodosPago:
            metodos = "\n".join(
                f"- {m.nombre}" + (f": {m.detalle}" if m.detalle.strip() else "")
                for m in info.metodosPago
            )
            return CommerceOutcome(
                handled=True,
                reply_text=(
                    "No tenemos una imagen de QR vigente cargada en este momento.\n"
                    f"Formas de pago disponibles:\n{metodos}\n"
                    "Si necesitas el QR, puedo pasarte con una persona del equipo."
                ),
                pending_cart=pending_cart,
                pending_action=pending_action,
                preserve_pii_tokens=preserve,
                action="business_qr_missing",
            )
        return CommerceOutcome(
            handled=True,
            reply_text=MISSING_DATA_REPLY,
            pending_cart=pending_cart,
            pending_action=pending_action,
            action="business_qr_missing",
        )

    # 2) Formas de pago
    if wants_pay:
        if not info.metodosPago:
            return CommerceOutcome(
                handled=True,
                reply_text=MISSING_DATA_REPLY,
                pending_cart=pending_cart,
                pending_action=pending_action,
                action="business_payment_missing",
            )
        lineas = [
            f"- {m.nombre}" + (f": {m.detalle}" if m.detalle.strip() else "")
            for m in info.metodosPago
        ]
        nota_qr = (
            f"\nTambién contamos con QR vigente (hasta {info.qr.vigenteHasta}); "
            "escríbeme «pásame el QR» si lo necesitas."
            if info.qr is not None
            else ""
        )
        return CommerceOutcome(
            handled=True,
            reply_text="Formas de pago disponibles:\n" + "\n".join(lineas) + nota_qr,
            pending_cart=pending_cart,
            pending_action=pending_action,
            preserve_pii_tokens=preserve,
            action="business_payment_methods",
        )

    # 3) Horario y/o ubicación (si preguntó ambos, incluir ambos)
    partes: list[str] = []
    if wants_hours:
        h = info.horarioTexto.strip() or info.recojoHorario.strip()
        if h:
            partes.append(f"Horario de atención: {h}")
            if info.recojoHorario.strip() and info.recojoHorario.strip() != h:
                partes.append(f"Horario de recojo en tienda: {info.recojoHorario.strip()}")
    if wants_loc:
        d = info.direccion.strip() or info.recojoDireccion.strip()
        if d:
            partes.append(f"Dirección: {d}")
            if info.recojoDireccion.strip() and info.recojoDireccion.strip() != d:
                partes.append(f"Dirección de recojo: {info.recojoDireccion.strip()}")
        if info.ubicacionLink.strip():
            partes.append(f"Ubicación: {info.ubicacionLink.strip()}")
            preserve.add(info.ubicacionLink.strip())

    if not partes:
        return CommerceOutcome(
            handled=True,
            reply_text=MISSING_DATA_REPLY,
            pending_cart=pending_cart,
            pending_action=pending_action,
            action="business_info_missing",
        )

    return CommerceOutcome(
        handled=True,
        reply_text="\n".join(partes),
        pending_cart=pending_cart,
        pending_action=pending_action,
        preserve_pii_tokens=preserve,
        action="business_info",
    )
