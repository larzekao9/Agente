"""Hechos comerciales con procedencia (Agente #11).

Un importe solo vale junto al producto al que pertenece: «Bs 185» del rodillo no autoriza decir
que el taladro cuesta Bs 185. Cada hecho dice de qué negocio y de qué operación salió y cuándo,
para poder demostrarlo y para no repetir un precio viejo.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from nova.commerce.money import CURRENCY, cents, money

# Decisión 2 de #11: un precio leído vale 10 minutos dentro de la conversación.
FACT_TTL = timedelta(minutes=10)

AmountRole = Literal[
    "precio_unitario", "subtotal", "total", "presupuesto", "saldo", "falta", "envio", "otro"
]
# Importes que no son de un producto: pueden aparecer en una frase sin nombrar ninguno.
GLOBAL_ROLES: frozenset[str] = frozenset(
    {"total", "presupuesto", "saldo", "falta", "envio", "otro"}
)


def now() -> datetime:
    return datetime.now(UTC)


@dataclass
class ProductFact:
    product_id: str
    nombre: str
    precio: str  # Decimal como texto: se guarda en el estado del grafo (JSON)
    stock: float
    tenant_id: str
    source: str
    fetched_at: str
    descripcion: str = ""
    categoria: str = ""
    atributos: dict[str, str] = field(default_factory=dict)
    mayoreo_desde: float = 0
    moneda: str = CURRENCY

    @property
    def price(self) -> Decimal:
        return money(self.precio)

    @property
    def available(self) -> bool:
        return self.stock > 0

    def is_fresh(self, at: datetime | None = None) -> bool:
        return (at or now()) - datetime.fromisoformat(self.fetched_at) <= FACT_TTL


@dataclass
class AmountFact:
    amount: str
    role: AmountRole
    product_ids: list[str] = field(default_factory=list)

    @property
    def cents(self) -> int:
        return cents(self.amount)


@dataclass
class FactLedger:
    """Lo que el código sabe en este turno y puede decirse al cliente."""

    products: dict[str, ProductFact] = field(default_factory=dict)
    amounts: list[AmountFact] = field(default_factory=list)
    # Cantidades que valen por producto (líneas del carrito, umbral mayorista).
    quantities: dict[str, list[int]] = field(default_factory=dict)

    def add_product(self, fact: ProductFact) -> None:
        self.products[fact.product_id.upper()] = fact
        self.add_amount(fact.price, "precio_unitario", [fact.product_id])
        if fact.mayoreo_desde > 0:
            self.add_quantity(fact.product_id, int(fact.mayoreo_desde))

    def add_amount(
        self, amount: Decimal | float | str, role: AmountRole, product_ids: list[str] | None = None
    ) -> None:
        fact = AmountFact(str(money(amount)), role, [p.upper() for p in product_ids or []])
        if fact not in self.amounts:
            self.amounts.append(fact)

    def add_line(self, product_id: str, quantity: int, unit_price: Decimal | float | str) -> None:
        self.add_quantity(product_id, quantity)
        self.add_amount(money(unit_price) * quantity, "subtotal", [product_id])

    def add_quantity(self, product_id: str, quantity: int) -> None:
        known = self.quantities.setdefault(product_id.upper(), [])
        if quantity not in known:
            known.append(quantity)

    def amounts_of(self, product_id: str) -> set[int]:
        pid = product_id.upper()
        return {a.cents for a in self.amounts if pid in a.product_ids}

    def global_amounts(self) -> set[int]:
        return {a.cents for a in self.amounts if a.role in GLOBAL_ROLES}

    def all_amounts(self) -> set[int]:
        return {a.cents for a in self.amounts}

    def merge(self, other: FactLedger) -> None:
        for fact in other.products.values():
            self.products[fact.product_id.upper()] = fact
        for amount in other.amounts:
            if amount not in self.amounts:
                self.amounts.append(amount)
        for pid, quantities in other.quantities.items():
            for q in quantities:
                self.add_quantity(pid, q)

    def to_state(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_state(cls, data: dict[str, Any] | None) -> FactLedger:
        if not data:
            return cls()
        return cls(
            products={k: ProductFact(**v) for k, v in (data.get("products") or {}).items()},
            amounts=[AmountFact(**a) for a in data.get("amounts") or []],
            quantities={k: list(v) for k, v in (data.get("quantities") or {}).items()},
        )
