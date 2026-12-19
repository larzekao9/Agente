"""Dinero decimal en las fronteras nuevas (ADR-001): nunca `float` para sumar o restar."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

CURRENCY = "BOB"
_CENT = Decimal("0.01")


def money(value: float | int | str | Decimal) -> Decimal:
    """Importe con dos decimales. Un `float` entra por su texto para no arrastrar binario."""
    raw = value if isinstance(value, Decimal) else Decimal(str(value))
    return raw.quantize(_CENT, rounding=ROUND_HALF_UP)


def cents(value: float | int | str | Decimal) -> int:
    return int(money(value) * 100)


def fmt(value: float | int | str | Decimal) -> str:
    """Como lo ve el cliente: «Bs 185.00»."""
    return f"Bs {money(value):.2f}"


def total(values: list[Decimal]) -> Decimal:
    return money(sum(values, Decimal("0")))
