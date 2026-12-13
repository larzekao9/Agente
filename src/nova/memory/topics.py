"""Varios asuntos en una conversación: cuándo se pausa uno y cuándo se retoma.

Solo se abre otro pedido si el cliente lo pide con claridad: sumar un producto sigue yendo al
mismo carrito. Con dos candidatos posibles se pregunta, no se adivina.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from nova.execution.commerce_flow import (
    CATALOG_RE,
    PURCHASE_RE,
    normalize,
    product_tokens,
)

MAX_PAUSED = 3

# «aparte de eso» es «además»: por eso no cuenta.
_PAUSE_RE = re.compile(
    r"\b(por separado|aparte(?! de)\b|(en|para) otro pedido|(es|hacer|armar|quiero) otro pedido|"
    r"otra (compra|cotizacion)|antes de eso|"
    r"(dej\w+|guard\w+|pon\w*) .{0,30}?(para (despues|luego|mas tarde|otro momento)|"
    r"en (pausa|espera)))\b"
)
_RESUME_RE = re.compile(
    r"\b(volvamos|volver|regresemos|retom\w+|(seguimos|sigamos|continuemos|continuamos) con|"
    r"que paso con|y (lo|el pedido) (del?|que))\b"
)
# Señalan «el otro asunto» sin nombrar ningún producto.
_EARLIER_RE = re.compile(r"\b(de antes|anterior|el otro|lo otro|que dejamos|en pausa|pendiente)\b")
_NOT_PRODUCTS = frozenset(
    [
        "volvamos",
        "volver",
        "regresemos",
        "retomemos",
        "retomar",
        "seguimos",
        "sigamos",
        "continuemos",
        "continuamos",
        "pedido",
        "carrito",
        "compra",
        "cotizacion",
        "antes",
        "anterior",
        "otro",
        "otra",
        "dejamos",
        "pausa",
        "pendiente",
        "paso",
        "que",
        "lo",
        "del",
        "con",
        "eso",
        "ese",
        "esa",
        "vimos",
        "viendo",
        "estabamos",
        "estaba",
        "ahora",
        "entonces",
        "mejor",
    ]
)


@dataclass(frozen=True)
class Switch:
    kind: Literal["none", "pause", "resume", "choose"] = "none"
    target: int | None = None
    # Lo que queda por atender después de pausar («aparte quiero 1 pintura»).
    rest: str = ""
    options: list[dict[str, Any]] = field(default_factory=list)


def topic_label(data: dict[str, Any]) -> str:
    cart = data.get("pending_cart") or {}
    names = [str(ln["nombre"]) for ln in cart.get("lineas") or []]
    if disamb := cart.get("disambiguation"):
        names.append(str(disamb.get("query") or ""))
    extra = f" y {len(names) - 2} más" if len(names) > 2 else ""
    return ", ".join(names[:2]) + extra


def has_something(data: dict[str, Any]) -> bool:
    cart = data.get("pending_cart") or {}
    return bool(cart.get("lineas") or cart.get("disambiguation") or data.get("pending_action"))


def _words(text_norm: str) -> list[str]:
    return [
        word.rstrip("s")
        for word in product_tokens(text_norm)
        if len(word) >= 3 and word not in _NOT_PRODUCTS
    ]


def _mentions(words: list[str], data: dict[str, Any]) -> bool:
    cart = data.get("pending_cart") or {}
    names = [str(ln["nombre"]) for ln in cart.get("lineas") or []]
    if disamb := cart.get("disambiguation"):
        names.append(str(disamb.get("query") or ""))
    haystack = normalize(" ".join(names))
    return any(word in haystack for word in words)


def _rest_after_pause(text: str) -> str:
    """Lo que sigue pidiendo tras pausar; vacío si solo pidió dejarlo."""
    t = normalize(text)
    match = _PAUSE_RE.search(t)
    assert match is not None
    rest = f"{t[: match.start()]} {t[match.end() :]}".strip(" ,.;:y")
    asks = PURCHASE_RE.search(rest) or CATALOG_RE.search(rest) or "?" in rest
    return " ".join(rest.split()) if asks and _words(rest) else ""


def _choice(text_norm: str, choices: list[dict[str, Any]]) -> int | None:
    number = re.fullmatch(r"(?:el |la |opcion |numero )?(\d)[\s.!]*", text_norm)
    if number and 0 < int(number.group(1)) <= len(choices):
        return int(choices[int(number.group(1)) - 1]["id"])
    words = _words(text_norm)
    named = [c for c in choices if any(w in normalize(str(c["label"])) for w in words)]
    return int(named[0]["id"]) if len(named) == 1 else None


def plan_switch(
    text: str,
    current: dict[str, Any],
    paused: list[tuple[int, dict[str, Any]]],
) -> Switch:
    """`current` son los datos del tema activo; `paused`, los que esperan."""
    t = normalize(text)
    choices = current.get("topic_choices") or []
    if (chosen := _choice(t, choices)) is not None and chosen in dict(paused):
        return Switch("resume", chosen)

    if _PAUSE_RE.search(t) and has_something(current):
        return Switch("pause", rest=_rest_after_pause(text))

    if not paused or not _RESUME_RE.search(t):
        return Switch()
    words = _words(t)
    if words:
        found = [(i, data) for i, data in paused if _mentions(words, data)]
        # Si también lo nombra el pedido en curso, se queda en él.
        if _mentions(words, current):
            return Switch()
    elif _EARLIER_RE.search(t) or not has_something(current):
        found = list(paused)
    else:
        return Switch()
    if len(found) == 1:
        return Switch("resume", found[0][0])
    if found:
        options = [{"id": i, "label": topic_label(data)} for i, data in found]
        return Switch("choose", options=options)
    return Switch()
