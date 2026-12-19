"""Plantillas deterministas de datos comerciales (Agente #11).

Presupuesto conjunto, alternativas sin agotados y umbral mayorista: las cuentas las hace el
código con `Decimal` y con los datos del ARM; el modelo, a lo sumo, pone una frase delante.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from nova.arm.client import OrderSystem
from nova.arm.schemas import Producto
from nova.commerce.facts import FACT_TTL, now
from nova.commerce.money import fmt, money, total
from nova.execution.arm_tools import tool_buscar_catalogo
from nova.execution.commerce_flow import (
    CommerceOutcome,
    _product_ref,
    _singular,
    normalize,
    pick_product,
    product_tokens,
)

# --- Presupuesto conjunto -----------------------------------------------------------------

JOINT_RE = re.compile(r"\b(ambos|ambas|los dos|las dos|juntos|todo|alcanza|alcanzaria|me da)\b")
REMAINDER_RE = re.compile(
    r"\b(sobra\w*|queda\w*|restante|vuelto|cuanto me falta|cuanto falta|me alcanza)\b"
)
_SEGMENT_RE = re.compile(r",|;|\by\b|\be\b|\bmas\b|\bcon\b|\+")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    {"para", "con", "por", "los", "las", "del", "que", "una", "uno", "sus", "mas", "sin", "como"}
)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("s"):
        word = word[:-1]
    if len(word) > 4 and word[-1] in "ao":
        word = word[:-1]
    return word


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in _WORD_RE.findall(normalize(text)) if len(w) >= 3 and w not in _STOP}


def joint_picks(text: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Un producto por cada cosa que nombró el cliente: el disponible que más se le parece."""
    picks: list[dict[str, Any]] = []
    for segment in _SEGMENT_RE.split(normalize(text)):
        words = _stems(segment) - {"tengo", "para", "presupuesto", "alcanza", "ambo"}
        if not words:
            continue
        scored = [
            (len(words & _stems(p["nombre"])), p)
            for p in products
            if float(p.get("stock") or 0) > 0 and not p.get("precio_vencido")
        ]
        best = max((s for s, _ in scored), default=0)
        if not best:
            continue
        top = sorted((p for s, p in scored if s == best), key=lambda p: float(p["precio_bs"]))
        if top[0]["id"] not in {p["id"] for p in picks}:
            picks.append(top[0])
    return picks


@dataclass
class BudgetPlan:
    lines: list[tuple[str, str, Decimal]]  # (id, nombre, precio)
    budget: Decimal
    read_at: str = ""

    @property
    def total(self) -> Decimal:
        return total([price for _, _, price in self.lines])

    @property
    def left(self) -> Decimal:
        return money(self.budget - self.total)

    def amounts(self) -> set[float]:
        return {float(p) for _, _, p in self.lines} | {
            float(self.total),
            float(self.budget),
            float(abs(self.left)),
        }

    def text(self) -> str:
        rows = "\n".join(f"- {name} ({pid}): {fmt(price)}" for pid, name, price in self.lines)
        if self.left >= 0:
            verdict = (
                f"Con tu presupuesto de {fmt(self.budget)} te alcanza y te sobran {fmt(self.left)}."
            )
        else:
            verdict = f"Con {fmt(self.budget)} no alcanza: faltan {fmt(-self.left)}."
        return f"{rows}\nTotal: {fmt(self.total)}. {verdict}"

    def remainder_text(self) -> str:
        if self.left >= 0:
            return (
                f"Con {fmt(self.budget)} y un total de {fmt(self.total)}, "
                f"te sobrarían {fmt(self.left)}."
            )
        return (
            f"El total es {fmt(self.total)}: con {fmt(self.budget)} te faltarían {fmt(-self.left)}."
        )

    def to_state(self) -> dict[str, Any]:
        return {
            "lineas": [{"id": i, "nombre": n, "precio_bs": str(p)} for i, n, p in self.lines],
            "presupuesto": str(self.budget),
            "leido_en": self.read_at or now().isoformat(),
        }

    def is_fresh(self) -> bool:
        return _is_fresh({"_fetched_at": self.read_at}, now())

    def repriced(self, seen: list[dict[str, Any]]) -> BudgetPlan | None:
        """Las mismas líneas con el precio de hoy; None si alguno no se pudo volver a leer."""
        by_id = {str(p.get("id")): p for p in seen}
        lines = []
        for pid, name, _ in self.lines:
            p = by_id.get(pid)
            if p is None or p.get("precio_vencido") or not _is_fresh(p, now()):
                return None
            lines.append((pid, name, money(p["precio_bs"])))
        return BudgetPlan(lines=lines, budget=self.budget, read_at=now().isoformat())

    @classmethod
    def from_state(cls, data: dict[str, Any] | None) -> BudgetPlan | None:
        if not data or not data.get("lineas"):
            return None
        return cls(
            lines=[(ln["id"], ln["nombre"], money(ln["precio_bs"])) for ln in data["lineas"]],
            budget=money(data["presupuesto"]),
            read_at=str(data.get("leido_en") or ""),
        )


def budget_plan(
    text: str, budget: float | None, products: list[dict[str, Any]]
) -> BudgetPlan | None:
    """«Tengo 250 para pintura y un rodillo, ¿me alcanza?»: suma y saldo, sin armar pedido."""
    if budget is None or not products:
        return None
    picks = joint_picks(text, products)
    if len(picks) < 2:
        return None
    return BudgetPlan(
        lines=[(str(p["id"]), str(p["nombre"]), money(p["precio_bs"])) for p in picks],
        budget=money(budget),
    )


# --- Alternativas y complementos ----------------------------------------------------------

COMPLEMENT_RE = re.compile(
    r"\b(accesori\w*|complement\w*|para aplicar\w*|aplicarl[ao]s?|con que (la |lo )?(aplico|pinto)|"
    r"que mas necesito|que me falta)\b"
)


def advice_choice(
    options: list[Producto],
    *,
    query: str,
    budget: float | None,
    seen: list[dict[str, Any]],
) -> tuple[list[Producto], list[Producto]]:
    """(recomendables, agotados ya vistos). Nunca un agotado ni algo por encima del tope."""
    q = normalize(query)
    available = [p for p in options if p.stock > 0]
    sold_out = [p for p in options if p.stock <= 0 and p.id in {s.get("id") for s in seen[:3]}]
    if budget is not None:
        available = [p for p in available if p.precio_bs <= budget]
    if COMPLEMENT_RE.search(q):
        # «¿Qué accesorio me sirve para aplicarla?»: no se recomienda lo que ya eligió.
        chosen = {s.get("id") for s in seen[:1]}
        objects = _stems(" ".join(str(s.get("nombre", "")) for s in seen[:1])) | _stems(q)
        rest = [p for p in available if p.id not in chosen]
        fits = [p for p in rest if objects & _stems(p.descripcion)]
        available = fits or rest
    return available, sold_out


def advice_text(picks: list[Producto], sold_out: list[Producto], budget: float | None) -> str:
    parts = [f"Ahora está agotado: {', '.join(p.nombre for p in sold_out)}."] if sold_out else []
    if not picks:
        cap = f" hasta {fmt(budget)}" if budget is not None else ""
        parts.append(f"No tengo una opción disponible{cap} para eso.")
        return "\n".join(parts)
    head = (
        f"Dentro de {fmt(budget)} te puedo ofrecer:" if budget is not None else "Te puedo ofrecer:"
    )
    rows = [
        f"- {p.nombre} ({p.id}): {fmt(p.precio_bs)}"
        + (f"\n  {p.descripcion.strip()}" if p.descripcion.strip() else "")
        for p in picks[:4]
    ]
    parts.append(head + "\n" + "\n".join(rows))
    return "\n".join(parts)


# --- Mayoreo ------------------------------------------------------------------------------

WHOLESALE_RE = re.compile(r"\b(mayoreo|mayorista|al por mayor|por mayor|precio por cantidad)\b")
_QTY_RE = re.compile(r"\b(\d{1,4})\b(?!\s*(?:mm|cm|m|w|l|kg|oz|hp|pulg\w*|\"|bs\b|bolivianos))")


_NOT_PRODUCT = frozenset(
    {
        "precio",
        "mayoreo",
        "mayorista",
        "mayor",
        "cantidad",
        "compro",
        "fueran",
        "tengo",
        "solo",
        "cotizacion",
        "informativa",
        "llevo",
        "pido",
        "quiero",
        "comprar",
    }
)


async def wholesale_outcome(
    arm: OrderSystem,
    *,
    tenant_id: str,
    product_name: str,
    text: str,
    quantity: int = 1,
    seen: list[dict[str, Any]] | None = None,
) -> CommerceOutcome:
    """El umbral mayorista real del catálogo. El precio especial lo decide una persona (regla 8)."""
    norm = normalize(text)
    # «10 candados» busca «candado»: el catálogo nombra el producto en singular.
    tokens = [
        _singular(t) for t in product_tokens(normalize(product_name)) if t not in _NOT_PRODUCT
    ]
    product: Producto | None = None
    if tokens:
        res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=" ".join(tokens))
        if res.unavailable:
            return CommerceOutcome(handled=False)
        candidates = [Producto.model_validate(p) for p in res.data.get("productos", [])]
        product, _ = pick_product(tokens, candidates)
    if product is None and seen:
        # «¿Y si fueran 12?»: sigue hablando del último producto que vio.
        res = await tool_buscar_catalogo(arm, tenant_id=tenant_id)
        by_id = {str(p["id"]): p for p in res.data.get("productos", [])}
        last = next((by_id[str(s["id"])] for s in seen if str(s.get("id")) in by_id), None)
        product = Producto.model_validate(last) if last else None
    if product is None:
        return CommerceOutcome(handled=False)
    found = _QTY_RE.search(norm)
    qty = int(found.group(1)) if found else (quantity if quantity > 1 else None)
    person = "El precio mayorista lo confirma una persona del equipo. ¿Quieres que te pase con una?"
    threshold = int(product.precio_mayoreo_desde_unidades)
    if threshold <= 0:
        reply = f"El {product.nombre} no tiene precio mayorista en el catálogo. {person}"
    else:
        reply = f"El {product.nombre} tiene precio mayorista desde {threshold} unidades."
        if qty is not None and qty < threshold:
            reply += f" Con {qty} todavía no llegas: te faltan {threshold - qty}."
        elif qty is not None:
            reply += f" Con {qty} ya llegas al mínimo."
        reply += f" {person}"
    return CommerceOutcome(
        handled=True, reply_text=reply, action="wholesale", products=[_product_ref(product)]
    )


# --- Frescura de lo ya visto (decisión 2 de #11) ------------------------------------------


def _is_fresh(product: dict[str, Any], at: datetime) -> bool:
    read = product.get("_fetched_at")
    if not read:
        return False  # estado anterior a #11: no se sabe cuándo se leyó
    try:
        return at - datetime.fromisoformat(str(read)) <= FACT_TTL
    except ValueError:
        return False


async def refresh_seen(
    arm: OrderSystem, *, tenant_id: str, seen: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Un precio visto hace más de 10 minutos se vuelve a leer del ARM antes de usarlo.

    Si el ARM no responde, el producto queda sin precio (`precio_vencido`): se puede nombrar,
    pero ningún importe suyo se autoriza ni entra en una suma.
    """
    at = now()
    if all(_is_fresh(p, at) for p in seen):
        return seen
    res = await tool_buscar_catalogo(arm, tenant_id=tenant_id)
    if res.unavailable:
        return [p if _is_fresh(p, at) else {**p, "precio_vencido": True} for p in seen]
    current = {str(p["id"]): Producto.model_validate(p) for p in res.data.get("productos", [])}
    refreshed: list[dict[str, Any]] = []
    for p in seen:
        if _is_fresh(p, at):
            refreshed.append(p)
        elif (found := current.get(str(p.get("id")))) is not None:
            refreshed.append(_product_ref(found))
        # Ya no está en el catálogo activo: se olvida.
    return refreshed
