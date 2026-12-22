"""Capa de entrada: convierte lo que llegó (varios mensajes y tipos) en un turno.

Lo que el agente entiende es texto e imágenes. Todo lo demás se contesta con un aviso escrito
por código, sin pasar por el modelo.
"""

import re
import unicodedata
from typing import Any

from pydantic import BaseModel, Field

MAX_TURN_CHARS = 2000

NOTICES = {
    "audio": "No pude escuchar su audio. ¿Me lo escribe, por favor?",
    "video": "Todavía no puedo ver videos. Mándeme una foto o escríbame qué necesita.",
    "document": (
        "Recibí su archivo, pero no puedo leerlo. Si es un comprobante de pago, "
        "envíelo como foto o captura."
    ),
    # Lo de «ver una vez» y otros tipos que WhatsApp no entrega a las empresas llegan así.
    "unknown": (
        "No me llegó el contenido de ese mensaje: los mensajes de «ver una vez» no les llegan "
        "a las tiendas. Envíelo como foto o audio normal, o escríbame qué necesita."
    ),
    "failed_media": "No pude recibir su archivo. ¿Puede enviarlo de nuevo?",
    "too_long": "Su mensaje es muy largo y solo leí la primera parte.",
}
GREETING = "¿En qué le ayudo?"
CONFIRM_BY_TEXT = "Para confirmar su pedido, respóndame «sí»."

_YES_EMOJI = frozenset("👍✅👌🆗")
_CONFIRM_QUESTION_RE = re.compile(r"¿[^?]*confirm", re.IGNORECASE)


class InboundTurn(BaseModel):
    """Lo que entra al agente en un turno."""

    text: str = ""
    notices: list[str] = Field(default_factory=list)
    # Con False no hay nada que interpretar: se contestan solo los avisos.
    needs_agent: bool = False


def _clean(text: str) -> str:
    """Quita caracteres invisibles (sirven para esconder órdenes) y normaliza las letras."""
    visible = "".join(
        ch
        for ch in unicodedata.normalize("NFKC", text)
        if ch in "\n‍" or unicodedata.category(ch) not in {"Cc", "Cf"}
    )
    return visible.strip()


def _has_words(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def build_turn(rows: list[dict[str, Any]], *, last_reply: str = "") -> InboundTurn:
    """Une los mensajes pendientes de una conversación en un solo turno."""
    lines: list[str] = []
    notices: list[str] = []
    emojis = ""
    has_image = False

    def _notice(key: str) -> None:
        if NOTICES[key] not in notices:
            notices.append(NOTICES[key])

    for row in rows:
        kind = str(row.get("message_type") or "text")
        if kind == "reaction":
            emojis += str(row.get("text_body") or "")
            continue
        text = _clean(str(row.get("text_body") or ""))
        if row.get("failed_media"):
            _notice("failed_media")
        elif kind == "image":
            has_image = True
        elif kind == "audio" and not text:
            _notice("audio")
        elif kind == "video":
            _notice("video")
        elif kind == "document" and not text:
            _notice("document")
        elif kind == "unknown" and not text:
            _notice("unknown")

        if not text:
            continue
        if _has_words(text):
            lines.append(text)
        else:
            emojis += text

    joined = "\n".join(lines)
    if len(joined) > MAX_TURN_CHARS:
        joined = joined[:MAX_TURN_CHARS]
        _notice("too_long")

    needs_agent = bool(joined) or has_image
    if not needs_agent and not notices:
        # Solo emojis, stickers o reacciones: nunca confirman un pedido por sí solos.
        asked_to_confirm = bool(_CONFIRM_QUESTION_RE.search(last_reply))
        if asked_to_confirm and _YES_EMOJI.intersection(emojis):
            notices.append(CONFIRM_BY_TEXT)
        elif any(str(r.get("message_type")) != "reaction" for r in rows):
            notices.append(GREETING)
    return InboundTurn(text=joined, notices=notices, needs_agent=needs_agent)
