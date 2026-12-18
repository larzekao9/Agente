"""Verificación por asociación (Agente #11): cada cifra con el producto que se nombra.

El texto que redacta el modelo se parte en cláusulas. En cada una se ven los productos nombrados
(por código o por las palabras propias de su nombre) y se exige:
- un importe pertenece a ESE producto, o es un importe global (total, presupuesto, saldo…);
- una cantidad es una de las que valen para ese producto (carrito, stock, umbral mayorista) o
  una que dijo el cliente;
- un producto agotado no se presenta como disponible;
- un atributo (color, medida…) es del producto nombrado, no de otro.
Una cláusula sin producto hereda el de la anterior: «Te recomiendo el rodillo. Cuesta Bs 45».
"""

from __future__ import annotations

import re
import unicodedata

from nova.commerce.facts import FactLedger, ProductFact
from nova.commerce.money import cents

_CLAUSE_SPLIT_RE = re.compile(r"[.;:!?¿¡\n,]+|\s+(?:y|e|pero|mientras|aunque)\s+")
_AMOUNT_RE = re.compile(
    r"(?:bs\.?|bob|\$)\s*(\d{1,3}(?:[ .]\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|(\d+(?:[.,]\d{1,2})?)\s*(?:bs\b|bolivianos)"
)
_QTY_RE = re.compile(
    r"\b(\d+)\s*(?:unidades?|uds?\b|piezas?|pzas?\b|candados?|latas?|cajas?|pares?)"
    r"|\bx\s?(\d+)\b"
    r"|\b(?:quedan|hay|tenemos|contamos con|solo)\s+(\d+)\b"
    r"|\b(\d+)\s+(?:disponibles?|en stock)\b"
)
_AVAILABLE_RE = re.compile(
    r"\b(disponibles?|en stock|hay stock|lo tenemos|la tenemos|si tenemos|si hay|puedes llevar)\b"
)
_UNAVAILABLE_RE = re.compile(r"agotad|\bno (hay|tenemos|esta disponible|queda)|\bsin stock\b")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    {"de", "del", "la", "el", "los", "las", "con", "para", "por", "en", "y", "un", "una", "sin"}
)


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _stem(word: str) -> str:
    """«blanca»/«blanco» y «candados»/«candado» deben coincidir."""
    if len(word) > 4 and word.endswith("s"):
        word = word[:-1]
    if len(word) > 4 and word[-1] in "ao":
        word = word[:-1]
    return word


def _words(text: str) -> list[str]:
    return [_stem(w) for w in _WORD_RE.findall(_norm(text)) if w not in _STOP]


def _amount_cents(raw: str) -> int | None:
    value = raw.replace(" ", "")
    if "," in value and "." in value:
        value = value.replace(".", "").replace(",", ".")
    elif "," in value:
        value = value.replace(",", ".")
    elif value.count(".") == 1 and len(value.split(".")[1]) == 3:
        value = value.replace(".", "")
    try:
        return cents(value)
    except ArithmeticError:
        return None


class _Matcher:
    """Reconoce productos por su código o por las palabras que solo su nombre tiene."""

    def __init__(self, products: list[ProductFact]) -> None:
        self.products = products
        names = {p.product_id: set(_words(p.nombre)) for p in products}
        self.own: dict[str, set[str]] = {}
        for p in products:
            others = [names[o.product_id] for o in products if o.product_id != p.product_id]
            shared = set.intersection(*others) if others else set()
            self.own[p.product_id] = {w for w in names[p.product_id] if w not in shared}

    def named(self, clause: str) -> list[ProductFact]:
        text = _norm(clause)
        words = set(_words(clause))
        hits: dict[str, int] = {}
        for p in self.products:
            if _norm(p.product_id) in text:
                hits[p.product_id] = 100
                continue
            n = len(self.own[p.product_id] & words)
            if n:
                hits[p.product_id] = n
        if not hits:
            return []
        best = max(hits.values())
        return [p for p in self.products if hits.get(p.product_id) == best]


def check_associations(text: str, ledger: FactLedger, *, customer_text: str = "") -> list[str]:
    """Violaciones de asociación en `text`. Vacío = cada cifra va con su producto."""
    if not ledger.products:
        return []
    matcher = _Matcher(list(ledger.products.values()))
    said_numbers = {int(n) for n in re.findall(r"\d+", customer_text)}
    said_amounts = {
        c
        for m in _AMOUNT_RE.finditer(_norm(customer_text))
        if (c := _amount_cents(m.group(1) or m.group(2) or "")) is not None
    } | {n * 100 for n in said_numbers}
    global_amounts = ledger.global_amounts() | said_amounts
    violations: list[str] = []
    context: list[ProductFact] = []
    for clause in _CLAUSE_SPLIT_RE.split(text):
        if not clause.strip():
            continue
        named = matcher.named(clause) or context
        if matcher.named(clause):
            context = named
        norm = _norm(clause)

        for m in _AMOUNT_RE.finditer(norm):
            amount = _amount_cents(m.group(1) or m.group(2) or "")
            if amount is None or amount in global_amounts:
                continue
            if named:
                own = set().union(*(ledger.amounts_of(p.product_id) for p in named))
                if amount not in own:
                    violations.append(f"importe_cruzado:{amount}")
            elif len(ledger.products) == 1:
                only = next(iter(ledger.products.values()))
                if amount not in ledger.amounts_of(only.product_id):
                    violations.append(f"importe_sin_respaldo:{amount}")
            elif amount not in ledger.all_amounts():
                violations.append(f"importe_sin_respaldo:{amount}")

        for m in _QTY_RE.finditer(norm):
            qty = int(next(g for g in m.groups() if g))
            if qty in said_numbers:
                continue
            pool = named or list(ledger.products.values())
            allowed: set[int] = set()
            for p in pool:
                allowed |= set(ledger.quantities.get(p.product_id.upper(), []))
                allowed.add(int(p.stock))
            if qty not in allowed:
                violations.append(f"cantidad_sin_respaldo:{qty}")

        sold_out = bool(named) and all(not p.available for p in named)
        if sold_out and _AVAILABLE_RE.search(norm) and not _UNAVAILABLE_RE.search(norm):
            violations.append("agotado_como_disponible:" + named[0].product_id)

        for p in named:
            for key, value in p.atributos.items():
                mine = _norm(value)
                if not mine or mine in norm:
                    continue
                for other in ledger.products.values():
                    theirs = _norm(other.atributos.get(key, ""))
                    if (
                        other.product_id != p.product_id
                        and theirs
                        and theirs != mine
                        and re.search(rf"\b{re.escape(theirs)}\b", norm)
                    ):
                        violations.append(f"atributo_cruzado:{p.product_id}:{key}")
    return sorted(set(violations))
