"""Respuestas fijas por código cuando el cerebro no puede o no debe atender."""

from __future__ import annotations

from typing import Any

from nova.config import Settings
from nova.ops.degradation import DegradationMode, build_degraded_reply, parse_degradation_mode

_TEXTO_SIN_ARM = {
    "usted": (
        "En este momento no pude consultar el sistema de la tienda. "
        "Ya avisé a una persona del equipo para que le atienda por aquí en cuanto pueda."
    ),
    "tu": (
        "En este momento no pude consultar el sistema de la tienda. "
        "Ya avisé a una persona del equipo para que te atienda por aquí en cuanto pueda."
    ),
}


def tema_intacto(topic_state: dict[str, Any] | None) -> dict[str, Any]:
    """Lo que el cliente tenía a medias, para respuestas que no lo atendieron de verdad.

    `store_memory` guarda lo que traiga el turno: sin esto, el carrito se borraría. La pregunta de
    cancelar no se conserva: un «sí» posterior ya no respondería a ella.
    """
    return {**(topic_state or {}), "pending_action": None}


def responder_sin_cerebro(
    modo: DegradationMode | str | None,
    settings: Settings,
    motivo: str = "",
    *,
    topic_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Devuelve las mismas claves que `turno_con_herramientas` para modos sin cerebro."""
    parsed = modo if isinstance(modo, DegradationMode) else parse_degradation_mode(modo)
    trato = "tu" if settings.agent_trato == "tu" else "usted"

    degraded = build_degraded_reply(parsed, trato=trato)
    if degraded is not None:
        clave = parsed.value
        route = "emergency" if parsed == DegradationMode.OFF else "handoff"
        route_source = "degradation"
        handoff = degraded.handoff_requested
        reply_text = degraded.text
        degradation_mode = parsed.value
    else:
        clave = "sin_arm"
        route = "handoff"
        route_source = "sin_arm"
        handoff = True
        reply_text = _TEXTO_SIN_ARM[trato]
        degradation_mode = parsed.value

    razon = motivo or clave
    return {
        "route": route,
        "route_source": route_source,
        "route_reason": razon,
        "model_tier": "none",
        "model_used": f"degraded:{clave}",
        "prompt_fingerprint": "",
        "turn_count": 1,
        "specialists_used": [],
        "guardrail_flags": [],
        "used_fallback": True,
        "handoff_requested": handoff,
        "fuera_de_tema": 0,
        "arm_calls": [],
        "reply_text": reply_text,
        "pending_cart": None,
        "pending_action": None,
        "topic_choices": None,
        "commerce_action": f"degraded_{clave}",
        "authorized_order_codes": [],
        "memory_note": {},
        "outbound_image": None,
        "reply_buttons": [],
        "escribio_arm": False,
        "degradation_mode": degradation_mode,
        **tema_intacto(topic_state),
    }
