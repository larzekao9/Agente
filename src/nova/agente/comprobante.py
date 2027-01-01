"""Registro de comprobantes de pago contra el ARM (nunca marca pagado)."""

from __future__ import annotations

import hashlib
from typing import Any

from pydantic import BaseModel, Field

from nova.agente import moneda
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
    paso = f"registrar_comprobante:{hashlib.sha256(image_bytes).hexdigest()[:16]}"
    try:
        comp = await arm.register_receipt(
            tenant_id=tenant_id,
            resource_id=resource_id,
            image_bytes=image_bytes,
            kapso_message_id=kapso_message_id,
            datos_leidos=datos_leidos,
            step=paso,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        if exc.codigo == "idempotency_conflicto_parametros":
            try:
                pedidos = await arm.get_customer_order(tenant_id=tenant_id, resource_id=resource_id)
            except (ArmApiError, ArmUnavailableError):
                pedidos = []
            en_revision = [
                p
                for p in pedidos
                if str(getattr(p.pagoEstado, "value", p.pagoEstado)) == "por_validar"
            ]
            if en_revision:
                codigos = {p.codigo.upper() for p in en_revision}
                return ArmToolResult(
                    ok=True,
                    reply_text=(
                        "Ya recibimos su comprobante y queda por validar: una persona del equipo "
                        "lo revisará y le confirmará."
                    ),
                    authorized_order_codes=codigos,
                )
            return ArmToolResult(
                ok=False,
                error_code=exc.codigo,
                reply_text=(
                    "No pude verificar el estado de su comprobante. "
                    "Le paso con una persona del equipo para revisarlo."
                ),
                data={"requiere_persona": True},
            )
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
            f"Recibimos su comprobante para {concepto_txt} ({moneda.escribir(comp.totalBs)}). "
            "Queda por validar: una persona del equipo lo revisará y te confirmará."
        ),
        data=comp.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
        authorized_order_codes={comp.pedidoCodigo.upper()},
    )
