"""«No, finalmente la de 3»: el cliente cambia una elección que ya está en el carrito."""

from __future__ import annotations

import re
from typing import Any

from nova.execution.commerce_flow import _match_option_choice, normalize

_CHANGE_RE = re.compile(
    r"\b(mejor|finalmente|al final|en vez|en lugar|cambi\w+|prefiero)\b|^no\b.*\b(la|el|las|los)\b"
)
# Sumar no es reemplazar, y «que sean 3» cambia la cantidad, no el producto.
_NOT_A_SWAP_RE = re.compile(
    r"\b(agrega\w*|anade|añade|tambien|ademas|suma\w*|otro[s]? \d+|que sean|unidades|cantidad)\b"
)
_POINTS_RE = re.compile(r"\b(la|el|las|los) \w+")
_THE_OTHER_RE = re.compile(r"\b(la|el) (otr[oa]|anterior|de antes)\b")


def _head(name: str) -> str:
    words = normalize(name).split()
    return words[0].rstrip("s") if words else ""


def find_revision(
    text: str,
    cart: dict[str, Any] | None,
    *,
    alternatives: dict[str, list[dict[str, Any]]] | None = None,
    seen: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """`(id que sale, producto que entra)`, solo si hay un único cambio posible."""
    lines = list((cart or {}).get("lineas") or [])
    t = normalize(text)
    if not lines or (cart or {}).get("disambiguation") or "?" in text:
        return None
    if not _CHANGE_RE.search(t) or _NOT_A_SWAP_RE.search(t) or not _POINTS_RE.search(t):
        return None
    in_cart = {str(ln["id"]) for ln in lines}
    found: dict[str, tuple[str, dict[str, Any]]] = {}
    for line in lines:
        item_id = str(line["id"])
        candidates = (alternatives or {}).get(item_id) or [
            p for p in seen or [] if _head(str(p["nombre"])) == _head(str(line["nombre"]))
        ]
        others = [p for p in candidates if str(p["id"]) not in in_cart]
        if not others:
            continue
        if _THE_OTHER_RE.search(t):
            chosen = others[0] if len(others) == 1 else None
        else:
            # Con la opción actual en la lista, «la de 4» estando ya la de 4 no cambia nada.
            chosen = _match_option_choice(t, candidates)
        if chosen is not None and str(chosen["id"]) not in in_cart:
            found[item_id] = (item_id, chosen)
    return next(iter(found.values())) if len(found) == 1 else None
