"""Elegir de una lista: escribiendo el número o tocando la opción en WhatsApp.

Todo lo que se ofrece va numerado. Lo que el cliente escribe («el 4», «2 y 5») o toca se
traduce aquí a lo que habría escrito con palabras, antes de que nadie lo interprete.
"""

import re
from typing import Any

from nova.execution.commerce_flow import NUMBER_WORDS, normalize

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
PRODUCT_PREFIX = "prod:"
# El turno es «muéstrame este producto»: un número o un toque, sin pedir nada con palabras.
PICK_ID = "ver_producto"
HOW_MANY = "¿Cuántas quiere agregar?"
SAY_PREFIX = "say:"

_QUANTITY = r"(\d{1,3}|" + "|".join(NUMBER_WORDS) + r")"
_UNITS = r"(?:\s+(?:pares|par|unidades|unidad|piezas|pieza|cajas|caja|mas))*"
# «agregar 2 pares», «suma una», «2 más»: cuánto, sin decir de qué.
_ADD_RE = re.compile(
    r"^\W*(?:y\s+)?(?:(?:agrega(?:r|me)?|anade|anadir|anademe|suma(?:r|me)?|ponme)\s+"
    + _QUANTITY
    + _UNITS
    + r"|(?:(?:dame|quiero)\s+)?"
    + _QUANTITY
    + r"(?:\s+(?:pares?|unidades?))?\s+mas)\W*$"
)
# Opciones de menú que son una acción, no el nombre de algo.
_MENU_ACTIONS = (
    "continuar con esto",
    "buscar otra cosa",
    "ver otra cosa",
    "ver productos disponibles",
    "consultar un pedido",
    "hablar con una persona",
)
_DELIVERY_QUESTION_RE = re.compile(r"reco(ges?|ger|jo)\b[^?]*\bdelivery\b[^?]*\?")
_CONFIRM_QUESTION_RE = re.compile(r"\b(lo confirmas?|confirmas? el pedido)\b\s*\?")
_SHIPPING_QUESTION_RE = re.compile(r"directo al repartidor\b[^?]*\?")


_PAGE_RANGE_RE = re.compile(r"\bdel\s+\d{1,3}\s+al\s+\d{1,3}\b", re.I)


def listed_products(reply: str) -> dict[int, str]:
    """Número → nombre de cada producto de la última lista."""
    return {int(n): name for n, name in _PRODUCT_RE.findall(reply)}


def expand_numbers(text: str, last_reply: str) -> str:
    """«dame 2 del 4» → «dame 2 de <producto 4>», solo si acabamos de mostrar esa lista."""
    if HOW_MANY in last_reply and re.fullmatch(r"\W*\d{1,3}\W*", text):
        return f"quiero {re.sub(r'\\D', '', text)}"
    items = listed_products(last_reply)
    # «del 11 al 20» pide una página, no los productos 11 y 20.
    if not items or _PAGE_RANGE_RE.search(text):
        return text
    if _ONLY_NUMBERS_RE.match(text):
        numbers = [int(n) for n in re.findall(r"\d+", text)]
        if all(n in items for n in numbers):
            return "\n".join(items[n] for n in numbers)
        return text
    if "\n" in text:
        # Varios mensajes juntos («1» y «¿qué características tiene?»): cada uno por separado.
        return "\n".join(expand_numbers(line, last_reply) for line in text.split("\n"))
    plain = re.sub(r"\bdel\s+(?=\d)", "de el ", text, flags=re.I)
    out = _REFERENCE_RE.sub(lambda m: items.get(int(m.group(1)), m.group(0)), plain)
    return text if out == plain else out


def only_picks(text: str, last_reply: str) -> bool:
    """¿El mensaje son solo números de la lista de productos que acabamos de mostrar?"""
    items = listed_products(last_reply)
    return bool(items and _ONLY_NUMBERS_RE.match(text)) and all(
        int(n) in items for n in re.findall(r"\d+", text)
    )


def added_quantity(text: str) -> int | None:
    """Cuánto pide sumar cuando no nombra el producto."""
    if not (found := _ADD_RE.match(normalize(text))):
        return None
    said = found.group(1) or found.group(2)
    return int(said) if said.isdigit() else NUMBER_WORDS[said]


def tapped(reply_id: str, last_reply: str) -> tuple[str, bool] | None:
    """(lo que equivale a tocar, si es elegir un producto). `None` si no es de estas listas."""
    if reply_id.startswith(SAY_PREFIX):
        return reply_id.removeprefix(SAY_PREFIX), False
    if reply_id.startswith(PRODUCT_PREFIX):
        return reply_id.removeprefix(PRODUCT_PREFIX).partition(":")[2], True
    if reply_id.startswith(OPTION_PREFIX):
        number, _, label = reply_id.removeprefix(OPTION_PREFIX).partition(":")
        # En la lista vigente basta el número; una lista vieja se entiende por su nombre.
        if not label or f"{number}. {label}" in last_reply:
            return number, False
        return label, normalize(label) not in _MENU_ACTIONS
    return None


def _row(number: str, rest: str) -> dict[str, str]:
    product = _PRODUCT_RE.match(f"{number}. {rest}")
    if product:
        name = product.group(2)
        row_id = f"{PRODUCT_PREFIX}{number}:{name}"[:200]
        price = rest[product.end() - len(number) - 2 :].strip()
        description = f"{price} · {name}"
    else:
        name, _, price = rest.partition(": ")
        # La negrita de WhatsApp («*Nombre*») no va en el título de una fila.
        name, price = name.replace("*", "").strip(), price.replace("*", "").replace("_", "").strip()
        row_id, description = f"{OPTION_PREFIX}{number}:{name}"[:200], price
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
    # Unas preguntas numeradas no son opciones: tocarlas no le responde nada al agente.
    preguntas = any("?" in rest or "¿" in rest for _, rest in rows)
    if 2 <= len(rows) <= MAX_ROWS and not preguntas:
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
