"""Capa 7: Modos de degradación e interruptor de emergencia (§9, Fase 2)."""

from enum import StrEnum

from pydantic import BaseModel


class DegradationMode(StrEnum):
    """Modos operativos controlados por capacidad o incidente."""

    NORMAL = "normal"
    READ_ONLY = "read_only"
    NO_LLM = "no_llm"
    HUMAN_ONLY = "human_only"
    OFF = "off"


class FallbackReply(BaseModel):
    """Respuesta determinista cuando el agente opera en modo degradado."""

    text: str
    handoff_requested: bool = False
    delivery_mode: str = "text"


def parse_degradation_mode(raw: str | None) -> DegradationMode:
    """Convierte una cadena de configuración en DegradationMode válido."""
    if not raw:
        return DegradationMode.NORMAL
    normalized = raw.strip().lower()
    try:
        return DegradationMode(normalized)
    except ValueError:
        return DegradationMode.NORMAL


def build_degraded_reply(mode: DegradationMode, *, trato: str = "usted") -> FallbackReply | None:
    """Devuelve una respuesta determinista sin LLM para modos que bloquean el flujo normal."""
    tu = trato == "tu"
    if mode == DegradationMode.OFF:
        return FallbackReply(
            text=(
                "En este momento nuestro asistente automático está en mantenimiento. "
                "Por favor intenta nuevamente en unos minutos."
                if tu
                else "En este momento nuestro asistente automático está en mantenimiento. "
                "Por favor intente nuevamente en unos minutos."
            ),
            handoff_requested=False,
        )

    if mode == DegradationMode.HUMAN_ONLY:
        return FallbackReply(
            text=(
                "Te estamos conectando con una persona de nuestro equipo para atenderte "
                "directamente. En breve te responderán por aquí."
                if tu
                else "Le estamos conectando con una persona de nuestro equipo para atenderle "
                "directamente. En breve le responderán por aquí."
            ),
            handoff_requested=True,
        )

    if mode == DegradationMode.NO_LLM:
        return FallbackReply(
            text=(
                "En este momento nuestro asistente automático tiene capacidad limitada. "
                "Ya avisé a una persona del equipo para que te atienda por aquí en cuanto pueda."
                if tu
                else "En este momento nuestro asistente automático tiene capacidad limitada. "
                "Ya avisé a una persona del equipo para que le atienda por aquí en cuanto pueda."
            ),
            handoff_requested=True,
        )

    return None
