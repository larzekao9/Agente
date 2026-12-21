"""Capa 5: Registro de herramientas con lista blanca por especialista y control de riesgo (§6)."""

from typing import Literal

from pydantic import BaseModel

from nova.context.prompts import SpecialistName

RiskLevel = Literal["low", "medium", "high"]


class ToolDefinition(BaseModel):
    """Metadatos y permisos declarativos de una herramienta del agente."""

    name: str
    description: str
    risk: RiskLevel
    allowed_specialists: frozenset[SpecialistName]
    read_only: bool = True


# Herramientas reservadas exclusivamente al panel del ARM (nunca disponibles para el agente)
HUMAN_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "confirmar_pago",
        "rechazar_pago",
        "aprobar_reembolso",
        "editar_precio",
        "ajustar_stock",
        "aplicar_descuento",
    }
)

AGENT_TOOL_REGISTRY: dict[str, ToolDefinition] = {
    "buscar_catalogo": ToolDefinition(
        name="buscar_catalogo",
        description="Consulta productos activos, precios y stock real desde la API del ARM.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "ventas"}),
        read_only=True,
    ),
    "cotizar_carrito": ToolDefinition(
        name="cotizar_carrito",
        description="Cotiza subtotal en el ARM (el envío por delivery se cotiza tras el pago).",
        risk="low",
        allowed_specialists=frozenset({"ventas"}),
        read_only=True,
    ),
    "buscar_politica": ToolDefinition(
        name="buscar_politica",
        description="Consulta políticas oficiales y FAQ publicadas en el ARM o RAG.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "pagos", "postventa"}),
        read_only=True,
    ),
    "consultar_ofertas": ToolDefinition(
        name="consultar_ofertas",
        description="Consulta ofertas vigentes publicadas en el ARM (solo lectura).",
        risk="low",
        allowed_specialists=frozenset({"atencion", "ventas"}),
        read_only=True,
    ),
    "informacion_negocio": ToolDefinition(
        name="informacion_negocio",
        description="Lee horario, dirección, medios de pago y QR del negocio en el ARM.",
        risk="low",
        # postventa lo necesita para saber si el negocio hace delivery antes de citar la política.
        allowed_specialists=frozenset({"ventas", "atencion", "pagos", "postventa"}),
        read_only=True,
    ),
    "registrar_datos_delivery": ToolDefinition(
        name="registrar_datos_delivery",
        description="Envía al ARM la ubicación y el teléfono para cotizar el delivery.",
        risk="medium",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "elegir_pago_envio": ToolDefinition(
        name="elegir_pago_envio",
        description="Registra si el envío se paga al repartidor o a la tienda.",
        risk="medium",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "pasar_a_recojo": ToolDefinition(
        name="pasar_a_recojo",
        description="Cambia a recojo en tienda un pedido pagado de delivery antes de pedirse.",
        risk="medium",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "consultar_pedido": ToolDefinition(
        name="consultar_pedido",
        description="Consulta el estado del pedido del cliente en el ARM (aislado por resourceId).",
        risk="low",
        allowed_specialists=frozenset({"ventas", "pagos", "postventa"}),
        read_only=True,
    ),
    "crear_pedido": ToolDefinition(
        name="crear_pedido",
        description="Crea pedido en el ARM con precios y reserva de stock calculados por el ARM.",
        risk="medium",
        allowed_specialists=frozenset({"ventas"}),
        read_only=False,
    ),
    "registrar_comprobante": ToolDefinition(
        name="registrar_comprobante",
        description="Registra comprobante en el ARM en estado por_validar (nunca marca pagado).",
        risk="medium",
        allowed_specialists=frozenset({"pagos"}),
        read_only=False,
    ),
    "cancelar_pedido": ToolDefinition(
        name="cancelar_pedido",
        description="Solicita cancelar un pedido aún no pagado ni despachado en el ARM.",
        risk="medium",
        allowed_specialists=frozenset({"ventas", "postventa"}),
        read_only=False,
    ),
    "modificar_pedido": ToolDefinition(
        name="modificar_pedido",
        description="Cambia un pedido sin pagar (productos, cantidades, entrega) en el ARM.",
        risk="medium",
        allowed_specialists=frozenset({"ventas", "postventa"}),
        read_only=False,
    ),
    "solicitar_devolucion": ToolDefinition(
        name="solicitar_devolucion",
        description="Crea solicitud de devolución en el ARM sujeta a aprobación humana.",
        risk="medium",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "escalar_a_humano": ToolDefinition(
        name="escalar_a_humano",
        description="Silencia al agente en su BD y crea tarea atencion_cliente en el ARM.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "ventas", "pagos", "postventa", "handoff"}),
        read_only=False,
    ),
    "avisar_conversacion": ToolDefinition(
        name="avisar_conversacion",
        description="Avisa al ARM un resumen enmascarado de la conversación para la bandeja.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "ventas", "pagos", "postventa", "handoff"}),
        read_only=False,
    ),
}


def is_tool_allowed_for_specialist(tool_name: str, specialist: SpecialistName) -> bool:
    """Verifica lista blanca por especialista y bloquea herramientas exclusivas de humanos."""
    if tool_name in HUMAN_ONLY_TOOLS:
        return False
    definition = AGENT_TOOL_REGISTRY.get(tool_name)
    if definition is None:
        return False
    return specialist in definition.allowed_specialists
