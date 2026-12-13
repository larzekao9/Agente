"""Errores de tipeo contra las palabras reales del catálogo del negocio («kandado», «pinura»)."""

from __future__ import annotations

import difflib
import re

from nova.arm.client import OrderSystem
from nova.arm.schemas import Producto
from nova.execution.commerce_flow import normalize

_WORD_RE = re.compile(r"[^\W\d_]+")
_MIN_LEN = 5


def fix_typos(text: str, vocabulary: set[str]) -> str:
    """Solo corrige lo casi idéntico; lo demás queda como lo escribió el cliente."""

    def fix(match: re.Match[str]) -> str:
        word = match.group(0)
        plain = normalize(word)
        if len(plain) < _MIN_LEN or plain in vocabulary or plain.rstrip("s") in vocabulary:
            return word
        sound = plain.replace("k", "c").rstrip("s")
        if sound in vocabulary:
            return sound
        close = difflib.get_close_matches(sound, vocabulary, n=1, cutoff=0.8)
        # «martillo» no es un «rotomartillo» mal escrito: el largo tiene que parecerse.
        return close[0] if close and abs(len(close[0]) - len(sound)) <= 2 else word

    return _WORD_RE.sub(fix, text)


def vocabulary_of(products: list[Producto]) -> set[str]:
    text = " ".join(f"{p.nombre} {p.marca} {p.categoria}" for p in products)
    return {w for w in _WORD_RE.findall(normalize(text)) if len(w) >= _MIN_LEN - 1}


async def fix_message(arm: OrderSystem, *, tenant_id: str, text: str) -> str:
    if not any(len(w) >= _MIN_LEN for w in _WORD_RE.findall(text)):
        return text
    try:
        products = await arm.search_catalog(tenant_id=tenant_id, query=None)
    except Exception:  # sin catálogo se sigue con el texto original
        return text
    return fix_typos(text, vocabulary_of(products))
