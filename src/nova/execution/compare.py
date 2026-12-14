"""«¿Por qué esa y no la otra?»: la comparación la escribe el código con datos del ARM."""

import re

from nova.arm.schemas import Producto
from nova.execution.commerce_flow import normalize, price_limit

_COMPARE_RE = re.compile(
    r"\bpor que\b.*\b(no|en vez|en lugar|es[ae]|est[ae]|recomend\w+|propon\w+|sugier\w+)\b|"
    r"\b(en vez|en lugar) de\b|\b(mejor|peor) que\b|\bdiferencia\w*\b|\bcompara\w*\b|"
    r"\b(es|seria) mejor\b|\bmas (potencia|potente)\b"
)
_NUMBER_RE = re.compile(r"\d+")
_FILLER = frozenset({"para", "como", "este", "esta"})
# Así empieza la comparación que escribe el código: sirve para saber qué se había propuesto.
_OURS = "Te propuse "


def is_comparison(text: str) -> bool:
    return bool(_COMPARE_RE.search(normalize(text)))


def asks_why(text: str) -> bool:
    return bool(re.search(r"\bpor que\b", normalize(text)))


def customer_budget(said: list[str]) -> float | None:
    """El último tope que dijo el cliente; `said` va del mensaje más viejo al más nuevo."""
    return next((limit for text in reversed(said) if (limit := price_limit(text))), None)


def _named(question: str, options: list[Producto]) -> list[Producto]:
    """Los productos que la pregunta nombra: por palabras del nombre y, si la dio, medida."""
    text = normalize(question)
    words = set(re.findall(r"[a-z]{4,}|\d+", text)) - _FILLER
    numbers = set(_NUMBER_RE.findall(text))
    found = {
        p.id: {w for w in words if re.search(rf"\b{w}(?!\d)", normalize(p.nombre))} for p in options
    }
    by_number = [p for p in options if numbers & set(_NUMBER_RE.findall(normalize(p.nombre)))]
    if numbers:
        # «el de 800 y el taladro»: entra por medida, o por una palabra que la medida no cubre.
        covered = set().union(*(found[p.id] for p in by_number)) if by_number else set()
        return [p for p in options if p in by_number or found[p.id] - covered]
    best = max((len(hits) for hits in found.values()), default=0)
    return [p for p in options if best and len(found[p.id]) == best]


def _recommended(options: list[Producto], last_reply: str) -> Producto | None:
    reply = normalize(last_reply)
    offered = [p for p in options if normalize(p.nombre) in reply]
    if last_reply.startswith(_OURS):
        offered.sort(key=lambda p: reply.index(normalize(p.nombre)))
        return offered[0] if offered else None
    return offered[0] if len(offered) == 1 else None


def _price(product: Producto) -> str:
    return f"{product.nombre} (Bs {product.precio_bs:.2f})"


def _against(
    first: Producto, other: Producto, budget: float | None, intro: str
) -> tuple[str, set[float]]:
    amounts = {float(first.precio_bs), float(other.precio_bs)}
    gap = float(other.precio_bs - first.precio_bs)
    difference = ""
    if gap:
        amounts.add(abs(gap))
        difference = f": Bs {abs(gap):.2f} {'más' if gap > 0 else 'menos'}"
    lines = [
        f"{intro}{_price(first)}: {first.descripcion}",
        f"{other.nombre} cuesta Bs {other.precio_bs:.2f}{difference}. {other.descripcion}",
    ]
    lines += [f"Además, {p.nombre} está agotado." for p in (first, other) if p.stock <= 0]
    if budget:
        amounts.add(budget)
        if first.precio_bs <= budget < other.precio_bs:
            over = float(other.precio_bs) - budget
            amounts.add(over)
            lines.append(
                f"Por eso te recomendé el primero: entra en tu tope de Bs {budget:.2f} y el "
                f"otro lo pasa por Bs {over:.2f}."
            )
    else:
        lines.append("¿Para qué trabajo lo vas a usar y hasta cuánto quieres gastar?")
    return "\n\n".join(lines), amounts


def compare_reply(
    options: list[Producto], *, question: str, last_reply: str, budget: float | None
) -> tuple[str, set[float]] | None:
    """Compara con datos del ARM; `None` si no está claro de qué productos se habla."""
    mine = _recommended(options, last_reply)
    named = _named(question, options)
    if mine is None:
        # Sin una recomendación única solo se comparan dos que el cliente nombró.
        return _against(named[0], named[1], budget, "") if len(named) == 2 else None

    others = [p for p in named if p.id != mine.id]
    if len(others) == 1:
        return _against(mine, others[0], budget, _OURS)
    if len(others) > 1:
        which = " o ".join(_price(p) for p in others)
        return f"¿Cuál comparo con {mine.nombre}: {which}?", {float(p.precio_bs) for p in others}
    if not asks_why(question):
        return None
    reply = f"{_OURS}{_price(mine)}: {mine.descripcion}"
    amounts = {float(mine.precio_bs)}
    if budget and mine.precio_bs <= budget:
        left = budget - float(mine.precio_bs)
        amounts |= {budget, left}
        reply += f"\n\nEntra en tu tope de Bs {budget:.2f} y te sobran Bs {left:.2f}."
    return reply, amounts
