"""Preguntas sobre la propia conversación: qué sabe hacer el agente y qué se le preguntó.

Se contestan por código: el modelo pequeño devolvía la pregunta o negaba haber hablado.
"""

import re

from nova.execution.commerce_flow import normalize

HELP_REPLY = (
    "Puedo mostrarte productos y precios, recomendarte cuál te sirve y armar tu pedido. "
    "También te digo horario, ubicación, formas de pago, políticas y el estado de un pedido, "
    "o te paso con una persona del equipo. ¿Qué necesitas?"
)
NOTHING_BEFORE_REPLY = "Es lo primero que me escribes. ¿En qué puedo ayudarte?"

_GREETING = r"^\W*(?:(?:hola|holq|ola|buen\w*(?: \w+)?|oye)\W+)?(?:y\s+)?"
_HELP_RE = re.compile(
    _GREETING
    + r"(?:(?:en|con)\s+que|como|que)\s+(?:cosas\s+)?"
    + r"(?:me\s+)?(?:pod\w*|pued\w*|sabes)\s+(?:ayudar\w*|hacer)(?:\s+por\s+mi)?\W*$"
)
_ASKED_RE = re.compile(
    _GREETING
    + r"que\s+(?:(?:fue|es)\s+lo\s+que\s+)?(?:te\s+)?(?:pregunte|dije|escribi)"
    + r"(?:\s+(?:antes|recien|hace\s+rato))?\W*$"
)


def about_the_chat(text: str, conversation: list[dict[str, str]]) -> str | None:
    """La respuesta fija, o `None` si el mensaje trata de otra cosa."""
    t = normalize(text)
    if _HELP_RE.match(t):
        return HELP_REPLY
    if not _ASKED_RE.match(t):
        return None
    said = [m["content"] for m in conversation if m["role"] == "user"]
    while said and normalize(said[-1]) == t:
        said.pop()
    if not said:
        return NOTHING_BEFORE_REPLY
    last = " ".join(said[-1].split())[:200]
    return f"Lo último que me escribiste fue: «{last}»."
