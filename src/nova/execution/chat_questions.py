"""Preguntas sobre la propia conversación: qué sabe hacer el agente y qué se le preguntó.

Se contestan por código: el modelo pequeño devolvía la pregunta o negaba haber hablado.
"""

import re

from nova.execution.commerce_flow import normalize

HELP_REPLY = (
    "Puedo mostrarte productos y precios, recomendarte cuál te sirve y armar tu pedido. "
    "También te digo horario, ubicación, formas de pago, políticas y el estado de un pedido, "
    "o te paso con una persona del equipo. ¿Qué necesita?"
)
OFF_TOPIC_REPLY = (
    "Eso no lo veo por aquí. Te ayudo con productos, precios y pedidos de la tienda. ¿Qué necesita?"
)
COMPLAINT_REPLY = "Disculpa si me equivoqué. ¿Qué está mal o qué querías ver? Lo corrijo."
COMPLAINT_AGAIN_REPLY = (
    "Perdone, sigo sin acertar. Escríbame qué producto o dato necesita, o le paso con una persona."
)
# Solo la queja suelta: si además dice qué quiere («no es del 11 al 20»), se atiende eso.
_COMPLAINT_RE = re.compile(
    r"^\W*(?:no\W+)?(?:(?:eso|esto|ta)\s+)?(?:esta\s+mal|no\s+esta\s+bien|(?:nada?|nad)\s+(?:q|que|aque)\s*ver|"
    r"(?:porque|porqie|por\s+que|pq)\s+inventas(?:\s+eso)?|me\s+(?:estas\s+)?m\w*(?:int|ient)\w*)\W*$"
)


def complaint_reply(text: str) -> str | None:
    """«esta mal», «nada que ver»: se pide la corrección en vez de sacar lo último visto."""
    return COMPLAINT_REPLY if _COMPLAINT_RE.match(normalize(text)) else None


NOTHING_BEFORE_REPLY = "Es lo primero que me escribes. ¿En qué puedo ayudarte?"

_GREETING = r"^\W*(?:(?:hola|holq|ola|buen\w*(?: \w+)?|oye)\W+)?(?:y\s+)?"
_HELP_RE = re.compile(
    _GREETING
    + r"(?:(?:en|con)\s+que|como|que)\s+(?:cosas\s+)?"
    + r"(?:me\s+)?(?:pod\w*|pued\w*|sabes)\s+(?:ayudar\w*|hacer)(?:\s+por\s+mi)?\W*$"
)
# Una cuenta suelta: el modelo la resolvía aunque se le dijera que no.
_SUM_RE = re.compile(
    _GREETING
    + r"(?:(?:cuanto|q|que)\s+(?:es|son|da)\s+)?\d+\s*(?:[+*/-]|por|mas|menos|entre)\s*\d+\W*$"
)
_ASKED_RE = re.compile(
    _GREETING
    + r"(?:que|q|qe)\s+(?:(?:fue|es)\s+lo\s+que\s+)?(?:te\s+)?(?:pregunte|dije|escribi)"
    + r"(?:\s+(?:antes|recien|hace\s+rato))?\W*$"
)


def about_the_chat(text: str, conversation: list[dict[str, str]]) -> str | None:
    """La respuesta fija, o `None` si el mensaje trata de otra cosa."""
    t = normalize(text)
    if _HELP_RE.match(t):
        return HELP_REPLY
    if _SUM_RE.match(t):
        return OFF_TOPIC_REPLY
    if not _ASKED_RE.match(t):
        return None
    said = [m["content"] for m in conversation if m["role"] == "user"]
    while said and normalize(said[-1]) == t:
        said.pop()
    if not said:
        return NOTHING_BEFORE_REPLY
    last = " ".join(said[-1].split())[:200]
    return f"Lo último que me escribiste fue: «{last}»."
