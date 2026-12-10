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


# Herramientas reservadas exclusivamente a personas desde el panel (RF-04, RF-15)
HUMAN_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "confirmar_pago",
        "rechazar_pago",
        "aprobar_reembolso",
    }
)

AGENT_TOOL_REGISTRY: dict[str, ToolDefinition] = {
    "buscar_catalogo": ToolDefinition(
        name="buscar_catalogo",
        description="Consulta productos, precios y stock real desde PostgreSQL.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "ventas"}),
        read_only=True,
    ),
    "buscar_politica": ToolDefinition(
        name="buscar_politica",
        description="Consulta políticas oficiales y FAQ en el RAG.",
        risk="low",
        allowed_specialists=frozenset({"atencion", "postventa"}),
        read_only=True,
    ),
    "consultar_pedido": ToolDefinition(
        name="consultar_pedido",
        description="Consulta el pedido del cliente con aislamiento por customer_id en código.",
        risk="low",
        allowed_specialists=frozenset({"pagos", "postventa"}),
        read_only=True,
    ),
    "calcular_envio": ToolDefinition(
        name="calcular_envio",
        description="Calcula tarifa oficial de envío o recojo desde shipping_zones.",
        risk="low",
        allowed_specialists=frozenset({"ventas"}),
        read_only=True,
    ),
    "crear_pedido": ToolDefinition(
        name="crear_pedido",
        description="Crea pedido en borrador con precios de BD, reserva TTL e idempotencia.",
        risk="medium",
        allowed_specialists=frozenset({"ventas"}),
        read_only=False,
    ),
    "modificar_pedido": ToolDefinition(
        name="modificar_pedido",
        description="Modifica ítems o entrega de un pedido aún editable.",
        risk="medium",
        allowed_specialists=frozenset({"ventas"}),
        read_only=False,
    ),
    "registrar_comprobante": ToolDefinition(
        name="registrar_comprobante",
        description="Registra comprobante para revisión humana (nunca marca pagado).",
        risk="medium",
        allowed_specialists=frozenset({"pagos"}),
        read_only=False,
    ),
    "abrir_ticket": ToolDefinition(
        name="abrir_ticket",
        description="Registra un ticket de reclamo o soporte postventa.",
        risk="low",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "solicitar_reembolso": ToolDefinition(
        name="solicitar_reembolso",
        description="Crea una solicitud de reembolso sujeta a aprobación humana.",
        risk="medium",
        allowed_specialists=frozenset({"postventa"}),
        read_only=False,
    ),
    "escalar_a_humano": ToolDefinition(
        name="escalar_a_humano",
        description="Deriva la conversación a una persona y detiene respuestas automáticas.",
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
