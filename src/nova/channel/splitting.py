"""WhatsApp limita el largo: un texto largo sale en varios mensajes, cortado donde se lee bien."""

from __future__ import annotations

from typing import Any

MAX_TEXT = 4096
MAX_CAPTION = 1024


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    parts: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = -1
        # Primero entre párrafos, luego entre líneas, luego entre palabras.
        for separator in ("\n\n", "\n", " "):
            cut = rest.rfind(separator, 0, limit + 1)
            if cut > 0:
                break
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return [*parts, rest] if rest else parts


def split_payload(delivery_mode: str, payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Lo que hay que encolar, en orden. Casi siempre es el mismo mensaje."""
    if delivery_mode == "text":
        text = str(payload.get("text") or "")
        if len(text) > MAX_TEXT:
            return [("text", {**payload, "text": part}) for part in split_text(text)]
    elif delivery_mode == "buttons":
        body = str(payload.get("body_text") or payload.get("text") or "")
        if len(body) > MAX_CAPTION:
            # WhatsApp admite 1024 caracteres con botones: lo anterior va antes, como texto.
            antes, _, pregunta = body.rpartition("\n\n")
            if antes and len(pregunta) <= MAX_CAPTION:
                return [
                    *(("text", {"text": p}) for p in split_text(antes)),
                    ("buttons", {**payload, "text": pregunta, "body_text": pregunta}),
                ]
            return [("text", {"text": p}) for p in split_text(body)]
    elif delivery_mode == "image":
        caption = str(payload.get("caption") or payload.get("text") or "")
        if len(caption) > MAX_CAPTION:
            image = {k: v for k, v in payload.items() if k not in ("caption", "text")}
            return [("image", image), *(("text", {"text": p}) for p in split_text(caption))]
    return [(delivery_mode, payload)]
