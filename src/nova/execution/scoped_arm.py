"""Lista blanca real: cada especialista solo puede llamar sus propias operaciones del ARM (§6)."""

from __future__ import annotations

from typing import Any

from nova.context.prompts import SpecialistName
from nova.execution.tool_registry import is_tool_allowed_for_specialist

# Método del cliente del ARM -> herramienta registrada.
METHOD_TOOLS: dict[str, str] = {
    "search_catalog": "buscar_catalogo",
    "quote_cart": "cotizar_carrito",
    "create_order": "crear_pedido",
    # ARM #5: emitir y confirmar la cotización forman parte de crear el pedido.
    "emit_quote": "crear_pedido",
    "confirm_quote": "crear_pedido",
    "get_customer_order": "consultar_pedido",
    "cancel_order": "cancelar_pedido",
    "request_return": "solicitar_devolucion",
    "register_receipt": "registrar_comprobante",
    "register_delivery_data": "registrar_datos_delivery",
    "choose_shipping_payment": "elegir_pago_envio",
    "search_policies": "buscar_politica",
    "get_business_info": "informacion_negocio",
    "get_public_info": "informacion_negocio",
    "request_human": "escalar_a_humano",
}


class ToolNotAllowedError(RuntimeError):
    """Un especialista intentó usar una operación fuera de su lista."""


class ScopedOrderSystem:
    """Envoltura del cliente del ARM que solo deja pasar las operaciones del especialista."""

    def __init__(
        self, arm: Any, specialist: SpecialistName, calls: list[str] | None = None
    ) -> None:
        self._calls = calls if calls is not None else []
        self._arm = arm
        self._specialist = specialist

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._arm, name)
        tool = METHOD_TOOLS.get(name)
        if tool is None:
            # Lo que no está en ninguna lista no se puede llamar.
            if callable(attr):
                raise ToolNotAllowedError(f"Operación sin registrar: {name}")
            return attr
        if not is_tool_allowed_for_specialist(tool, self._specialist):
            raise ToolNotAllowedError(f"{self._specialist} no puede usar {tool}")

        def _recorded(*args: Any, **kwargs: Any) -> Any:
            self._calls.append(tool)
            return attr(*args, **kwargs)

        return _recorded
