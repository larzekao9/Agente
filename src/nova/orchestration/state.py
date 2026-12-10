"""Capa 4: Esquema versionado del estado de conversación en LangGraph (§10b regla 3)."""

import operator
from typing import Annotated, Literal, TypedDict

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

    # Trazabilidad y salida del turno actual
    prompt_fingerprint: str
    model_used: str
    used_fallback: bool
    handoff_requested: bool
    reply_text: str

    # Historial acumulado entre turnos (persistido por el checkpointer)
    messages: Annotated[list[ConversationTurnMessage], operator.add]
