"""Elegir de una lista: escribiendo el número o tocando la opción en WhatsApp.

Todo lo que se ofrece va numerado. Lo que el cliente escribe («el 4», «2 y 5») o toca se
traduce aquí a lo que habría escrito con palabras, antes de que nadie lo interprete.
"""

import re
from typing import Any

from nova.execution.commerce_flow import normalize

# Arranque de una línea de catálogo, numerada o no.
BULLET = r"(?:-|\d{1,3}\.)"
_PRODUCT_RE = re.compile(r"^(\d{1,3})\. (.+?) \([A-Z]+-\d+\):", re.M)
_OPTION_RE = re.compile(r"^(\d{1,3})\. (.+)$", re.M)

# «4», «2 y 5», «2, 5 o 7»: el mensaje entero son números de la lista.
_ONLY_NUMBERS_RE = re.compile(r"^\W*\d{1,3}(?:\s*(?:,|y|o|e)\s*\d{1,3})*\W*$", re.I)
# «el 4», «la número 4», «opción 4», «#4». No «la de 3» (es una medida) ni «a la 1» (hora).
_REFERENCE_RE = re.compile(
    r"(?<!\ba )(?:\b(?:el|la)\s+(?:(?:numero|número|nro\.?|opcion|opción|producto|item)\s+)?"
    r"|\b(?:numero|número|nro\.?|opcion|opción|item)\s+|#)"
    r"(\d{1,3})\b(?!\s*(?:\"|”|'|mm\b|cm\b|m\b|w\b|l\b|kg\b|v\b|pulg|litro|metro|:|h\b))",
    re.I,
)

MAX_ROWS = 10
MAX_BODY = 1024
OPTION_PREFIX = "opt:"
SAY_PREFIX = "say:"

_DELIVERY_QUESTION_RE = re.compile(r"reco(ges|ger|jo)\b[^?]*\bdelivery\b[^?]*\?")
_CONFIRM_QUESTION_RE = re.compile(r"\b(lo confirmas|confirmas el pedido)\b\s*\?")
_SHIPPING_QUESTION_RE = re.compile(r"directo al repartidor\b[^?]*\?")


def listed_products(reply: str) -> dict[int, str]:
    """Número → nombre de cada producto de la última lista."""
    return {int(n): name for n, name in _PRODUCT_RE.findall(reply)}


def expand_numbers(text: str, last_reply: str) -> str:
    """«dame 2 del 4» → «dame 2 de <producto 4>», solo si acabamos de mostrar esa lista."""
    items = listed_products(last_reply)
    if not items:
        return text
    if _ONLY_NUMBERS_RE.match(text):
        numbers = [int(n) for n in re.findall(r"\d+", text)]
        if all(n in items for n in numbers):
            return " y ".join(items[n] for n in numbers)
        return text
    plain = re.sub(r"\bdel\s+(?=\d)", "de el ", text, flags=re.I)
    out = _REFERENCE_RE.sub(lambda m: items.get(int(m.group(1)), m.group(0)), plain)
    return text if out == plain else out


def tapped_text(reply_id: str) -> str | None:
    """Lo que equivale a tocar una opción; `None` si el botón no es de estas listas."""
    if reply_id.startswith(OPTION_PREFIX):
        number, _, name = reply_id.removeprefix(OPTION_PREFIX).partition(":")
        return name or number
    if reply_id.startswith(SAY_PREFIX):
        return reply_id.removeprefix(SAY_PREFIX)
    return None


def _row(number: str, rest: str) -> dict[str, str]:
    product = _PRODUCT_RE.match(f"{number}. {rest}")
    if product:
        name = product.group(2)
        row_id = f"{OPTION_PREFIX}{number}:{name}"[:200]
        price = rest[product.end() - len(number) - 2 :].strip()
        description = f"{price} · {name}"
    else:
        name, _, price = rest.partition(": ")
        row_id, description = f"{OPTION_PREFIX}{number}", price
    row = {"id": row_id, "title": f"{number}. {name}"[:24]}
    if description:
        row["description"] = description[:72]
    return row


def _buttons(*titles: str) -> list[dict[str, str]]:
    return [{"id": f"{SAY_PREFIX}{title}", "title": title} for title in titles]


def interactive_payload(text: str) -> tuple[str, dict[str, Any]] | None:
    """Cómo mandar la respuesta para que se pueda tocar. El texto va completo igualmente."""
    if len(text) > MAX_BODY:
        return None
    base = {"text": text, "body_text": text}
    rows = _OPTION_RE.findall(text)
    if 2 <= len(rows) <= MAX_ROWS:
        section = {"title": "Opciones", "rows": [_row(n, rest) for n, rest in rows]}
        return "list", {**base, "button_text": "Ver opciones", "sections": [section]}
    said = normalize(text)
    if _DELIVERY_QUESTION_RE.search(said):
        return "buttons", {**base, "buttons": _buttons("Recojo en tienda", "Delivery")}
    if _CONFIRM_QUESTION_RE.search(said):
        return "buttons", {**base, "buttons": _buttons("Sí, confirmo", "No")}
    if _SHIPPING_QUESTION_RE.search(said):
        return "buttons", {**base, "buttons": _buttons("Al repartidor", "Con la tienda")}
    return None
