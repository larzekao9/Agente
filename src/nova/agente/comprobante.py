"""Registro de comprobantes de pago contra el ARM (nunca marca pagado)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from nova.arm.client import (
    ARM_UNAVAILABLE_FALLBACK_MESSAGE,
    ArmApiError,
    ArmUnavailableError,
    OrderSystem,
)
from nova.arm.schemas import DatosLeidos


class ArmToolResult(BaseModel):
    """Resultado estandarizado de una herramienta respaldada por el ARM."""

    ok: bool
    unavailable: bool = False
    error_code: str | None = None
    reply_text: str
    data: dict[str, Any] = Field(default_factory=dict)
    authorized_amounts_bs: set[float] = Field(default_factory=set)
    authorized_order_codes: set[str] = Field(default_factory=set)


async def tool_registrar_comprobante(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    image_bytes: bytes,
    kapso_message_id: str,
    datos_leidos: DatosLeidos | None = None,
) -> ArmToolResult:
    """Registra un comprobante en el ARM en estado `por_validar` (nunca marca pagado)."""
    try:
        comp = await arm.register_receipt(
            tenant_id=tenant_id,
            resource_id=resource_id,
            image_bytes=image_bytes,
            kapso_message_id=kapso_message_id,
            datos_leidos=datos_leidos,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        mensajes = {
            "sin_pedido_por_pagar": (
                "No encontré un pedido pendiente de pago a tu nombre. "
                "Si desea hacer un pedido nuevo, dígame qué producto busca."
            ),
            "demasiados_comprobantes": (
                "Ya recibimos el máximo de comprobantes para este pedido y están en revisión. "
                "Si necesita ayuda, dígame y le paso con una persona del equipo."
            ),
            "imagen_invalida": (
                "No pude procesar esa imagen como comprobante (formato o tamaño no válido). "
                "Por favor envía una captura clara en JPG o PNG."
            ),
        }
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=mensajes.get(
                exc.codigo, f"No se pudo registrar el comprobante: {exc.message}"
            ),
        )

    amounts = {float(comp.totalBs)}
    if comp.montoLeidoBs is not None:
        amounts.add(float(comp.montoLeidoBs))
    concepto_txt = (
        f"el envío del pedido {comp.pedidoCodigo}"
        if comp.concepto.value == "envio"
        else f"el pedido {comp.pedidoCodigo}"
    )
    return ArmToolResult(
        ok=True,
        reply_text=(
            f"Recibimos su comprobante para {concepto_txt} (Bs {comp.totalBs:.2f}). "
            "Queda por validar: una persona del equipo lo revisará y te confirmará."
        ),
        data=comp.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
        authorized_order_codes={comp.pedidoCodigo.upper()},
    )
