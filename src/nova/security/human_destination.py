"""Destino humano (Agente #10, ADR-001): a quién avisa Nova cuando el cliente pide una persona.

Es un puerto de Nova: el núcleo no sabe qué sistema recibe el aviso. El ARM es un adaptador más
(`nova.arm.human`). Sin destino configurado Nova no promete conectar con nadie ni se calla.
"""

from __future__ import annotations

import re
from typing import Literal, Protocol

import structlog

logger = structlog.get_logger(__name__)

HumanRequestStatus = Literal["delivered", "failed", "not_configured"]


class HumanDestinationUnavailable(RuntimeError):
    """El destino existe pero no confirmó el aviso: se reintenta en el siguiente turno."""


class HumanHandoffDestination(Protocol):
    async def request(
        self, *, tenant_id: str, resource_id: str, summary: str, message_id: str
    ) -> None:
        """Avisa a una persona. Idempotente por `message_id`; falla con
        `HumanDestinationUnavailable` si el aviso no quedó confirmado."""
        ...


async def notify_human(
    destination: HumanHandoffDestination | None,
    *,
    tenant_id: str,
    resource_id: str | None,
    summary: str,
    message_id: str,
) -> HumanRequestStatus:
    """Lo que realmente pasó con el aviso; la respuesta al cliente debe decir eso y nada más."""
    if destination is None or not resource_id:
        return "not_configured"
    try:
        await destination.request(
            tenant_id=tenant_id, resource_id=resource_id, summary=summary, message_id=message_id
        )
    except HumanDestinationUnavailable as exc:
        logger.error("human_request_failed", error=type(exc.__cause__ or exc).__name__)
        return "failed"
    return "delivered"


def human_unavailable_reply(contact: str = "") -> str:
    """Pedido de persona sin destino: honesto, sin prometer una conexión que no existe."""
    where = f" Si lo prefieres, puedes comunicarte directamente al {contact}." if contact else ""
    return (
        "Por este canal no tengo cómo pasarte con una persona en este momento."
        f"{where} Mientras tanto, sigo aquí para ayudarte. ¿Qué necesitas?"
    )


# Agente #10: preguntar CUÁNDO o SI hay atención humana es una consulta (horario), no un pedido.
_ATTENTION_INFO_RE = re.compile(
    r"\b((a|hasta|desde|de) que hora|en que horario|que horario|que dias|cuando|"
    r"tienen|hay|atienden|atiende|domingos?|sabados?|feriados?|fines? de semana)\b"
)
# …salvo que además lo pida: «quiero hablar con una persona, ¿hay alguien?».
_ATTENTION_WANT_RE = re.compile(
    r"\b(quiero|quisiera|necesito|deseo|pasame|pasenme|conectame|comunicame|"
    r"me (puede|pueden|puedes) (pasar|comunicar|conectar)|ahora|ya mismo|urgente)\b"
)


def is_attention_question(norm: str) -> bool:
    """«¿Hasta qué hora puedo hablar con un asesor?» pregunta por la atención; no la pide.

    `norm` va en minúsculas y sin tildes. Una petición explícita gana sobre la duda.
    """
    return bool(_ATTENTION_INFO_RE.search(norm)) and not _ATTENTION_WANT_RE.search(norm)
