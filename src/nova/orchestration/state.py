"""Capa 4: Esquema versionado del estado de conversación en LangGraph (§10b regla 3)."""

import operator
from typing import Annotated, Any, Literal, TypedDict

from nova.context.prompts import SpecialistName

STATE_SCHEMA_VERSION = 1


class ConversationTurnMessage(TypedDict):
    """Mensaje persistido en el historial del checkpointer."""

    role: Literal["user", "assistant"]
    content: str


class NovaState(TypedDict, total=False):
    """Estado compartido del grafo de Nova, persistido por thread_id en PostgreSQL."""

    schema_version: int
    tenant_id: str
    conversation_id: str
    customer_id: str
    turn_count: int
    # Lo que escribió el cliente con los errores de tipeo corregidos (solo para entender).
    fixed_input: str
    degradation_mode: str

    # Entradas del turno actual
    user_input: str
    button_reply_id: str | None
    has_image: bool

    # Resultado del router híbrido
    route: SpecialistName
    route_source: str
    route_reason: str
    model_tier: Literal["small", "large"]

    # Supervisor: pasos pendientes por especialista y hechos acumulados del turno
    plan: list[dict[str, Any]]
    facts: dict[str, Any] | None
    specialists_used: list[str]
    customer_context: str
    # Toda la conversación anterior a este turno (sale de las bandejas, no del grafo).
    transcript: list[dict[str, str]]
    # Fragmentos de antes que hablan de lo mismo, buscados por vectores.
    related_past: list[str]
    # Productos que se le han mostrado en cualquier momento de la conversación.
    seen_products: list[dict[str, Any]]
    memory_note: dict[str, str]
    arm_calls: list[str]
    code_only: bool
    # Entre qué opciones se eligió cada producto del carrito, para poder volver atrás.
    alternatives: dict[str, list[dict[str, Any]]]
    # Se acaba de pausar, retomar o hay que preguntar cuál (solo este turno).
    topic_notice: dict[str, Any] | None
    # Pedidos entre los que se le pidió elegir.
    topic_choices: list[dict[str, Any]] | None
    # Persisten entre turnos: lo último que se le mostró al cliente.
    last_products: list[dict[str, Any]]
    # Agente #11: el último presupuesto conjunto (líneas, suma, presupuesto).
    budget_plan: dict[str, Any] | None
    # Lo que quiso llevar y no confirmó: no se pierde.
    saved_interest: list[dict[str, Any]]
    # Fase 1-3 (atención robusta): punto seguro, tropiezos, ARM caído y aviso humano pendiente.
    ancla: dict[str, Any] | None
    tropiezos: int
    last_focused_product_id: str | None
    arm_fail_count: int
    pending_human_request: dict[str, Any] | None
    # Agente #10: qué pasó con el último pedido de persona (delivered | failed | not_configured).
    human_request_status: str | None

    # Trazabilidad y salida del turno actual
    prompt_fingerprint: str
    model_used: str
    used_fallback: bool
    handoff_requested: bool
    reply_text: str

    # Comercio por código (Fase 2): identidad ante el ARM, carrito en curso y evidencia de cifras
    resource_id: str
    message_id: str
    media_storage_key: str | None
    pending_cart: dict[str, Any] | None
    pending_action: dict[str, Any] | None
    commerce_action: str
    authorized_amounts_bs: list[float]
    authorized_order_codes: list[str]
    preserve_pii_tokens: list[str]
    outbound_image: dict[str, str] | None

    # Historial acumulado entre turnos (persistido por el checkpointer)
    messages: Annotated[list[ConversationTurnMessage], operator.add]
