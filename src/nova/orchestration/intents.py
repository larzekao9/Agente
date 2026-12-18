"""Qué especialista atiende cada intención y qué acciones tienen trato especial."""

from typing import Any

from nova.context.prompts import (
    SpecialistName,
)
from nova.execution.commerce_flow import (
    CommerceOutcome,
    normalize,
)
from nova.execution.nlu_nlg import (
    IntentKind,
    TurnFacts,
    _action_required_groups,
)
from nova.execution.postsale_flow import CANCEL_RE as ORDER_CANCEL_RE
from nova.execution.postsale_flow import (
    RETURN_POLICY_RE,
    RETURN_RE,
)

MAX_HISTORY_MESSAGES = 12

SPECIALISTS: tuple[SpecialistName, ...] = ("atencion", "ventas", "pagos", "postventa", "handoff")

INTENT_SPECIALIST: dict[str, SpecialistName] = {
    "saludo": "atencion",
    "cortesia": "atencion",
    "horario": "atencion",
    "ubicacion": "atencion",
    "politica": "atencion",
    "mayoreo": "atencion",
    "envio": "atencion",
    "asesoria": "atencion",
    "producto": "atencion",
    "fuera_de_tema": "atencion",
    "pedido": "ventas",
    "carrito": "ventas",
    "formas_pago": "pagos",
    "qr": "pagos",
    "ya_pague": "pagos",
    "estado_pedido": "postventa",
    "cancelar": "postventa",
    "devolucion": "postventa",
    "persona": "handoff",
}


def owned_intent(intent: IntentKind, text: str) -> IntentKind:
    """Pedir cancelar o devolver es de postventa aunque se haya leído como pregunta de política."""
    if intent != "politica":
        return intent
    norm = normalize(text)
    if RETURN_POLICY_RE.search(norm):
        return intent
    if ORDER_CANCEL_RE.search(norm):
        return "cancelar"
    return "devolucion" if RETURN_RE.search(norm) else intent


# Pasos que no escriben nada en el ARM: admiten una frase natural delante.
_INTRO_ACTIONS = {
    "cart_started",
    "quoted",
    "ambiguous",
    "ask_delivery",
    "ask_change",
    "cart_view",
    "cart_cancelled",
    "out_of_stock",
}

_EXACT_BLOCK_ACTIONS = {
    "quoted",
    "cart_quoted",
    "order_created",
    "order_status",
    "ambiguous",
    "disambiguate",
    "catalog",
}


def _facts_from_outcome(
    outcome: CommerceOutcome, *, pending_cart: dict[str, Any] | None
) -> TurnFacts:
    """Hechos de un paso de flujo (carrito, cancelación, devolución o delivery)."""
    exact_blocks = [outcome.reply_text] if outcome.action in _EXACT_BLOCK_ACTIONS else []
    return TurnFacts(
        items=[
            {
                "tema": outcome.action or "flujo_activo",
                "bloque_exacto_adjunto": bool(exact_blocks),
                "respuesta_arm": outcome.reply_text,
            }
        ],
        exact_blocks=exact_blocks,
        fallback_parts=[outcome.reply_text],
        authorized_amounts_bs=set(outcome.authorized_amounts_bs),
        authorized_order_codes=set(outcome.authorized_order_codes),
        preserve_pii_tokens=set(outcome.preserve_pii_tokens),
        required_tokens=set(outcome.authorized_order_codes) if exact_blocks else set(),
        required_any_groups=_action_required_groups(outcome.action),
        outbound_image=outcome.outbound_image,
        pending_cart=pending_cart,
        pending_action=outcome.pending_action,
        escalate_summary=outcome.escalate_summary,
        action=outcome.action,
        read_only_blocked=outcome.action == "read_only_blocked",
    )


_READ_ONLY_INTENTS = frozenset(
    {
        "saludo", "cortesia", "horario", "ubicacion", "formas_pago", "qr", "politica", "envio",
        "producto", "estado_pedido", "asesoria", "mayoreo",
    }
)  # fmt: skip

_HUMAN_NOTIFY_FAILED_REPLY = (
    "Intenté avisar a una persona del equipo, pero el sistema no respondió en este momento. "
    "Dejé anotado tu pedido de ayuda para reintentarlo automáticamente; mientras tanto "
    "puedo seguir ayudándote por aquí. ¿Qué necesitas?"
)
