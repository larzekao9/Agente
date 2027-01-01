"""En qué moneda vende el negocio que se está atendiendo.

La misma tabla que `packages/comun/src/moneda.ts` del ARM. La moneda viaja en una variable de
contexto: cada turno corre en su propia tarea, así dos negocios a la vez no se mezclan.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import NamedTuple


class Moneda(NamedTuple):
    simbolo: str
    nombre: str
    decimales: int = 2
    coma_de_miles: bool = False


MONEDAS: dict[str, Moneda] = {
    "Bs": Moneda("Bs", "bolivianos"),
    "COP": Moneda("$", "pesos colombianos", 0),
    "PEN": Moneda("S/", "soles", 2, True),
    "USD": Moneda("US$", "dólares", 2, True),
    "ARS": Moneda("$", "pesos argentinos", 0),
    "CLP": Moneda("$", "pesos chilenos", 0),
    "PYG": Moneda("₲", "guaraníes", 0),
    "UYU": Moneda("$U", "pesos uruguayos"),
    "BRL": Moneda("R$", "reales"),
    "MXN": Moneda("$", "pesos mexicanos", 2, True),
    "CRC": Moneda("₡", "colones", 0),
    "GTQ": Moneda("Q", "quetzales", 2, True),
    "HNL": Moneda("L", "lempiras", 2, True),
    "NIO": Moneda("C$", "córdobas", 2, True),
    "DOP": Moneda("RD$", "pesos dominicanos", 2, True),
    "EUR": Moneda("€", "euros"),
}
_actual: ContextVar[str] = ContextVar("moneda_del_negocio", default="Bs")


def actual() -> Moneda:
    return MONEDAS[_actual.get()]


def codigo_actual() -> str:
    return _actual.get()


def usar(codigo: str | None) -> None:
    """Fija la moneda para lo que queda de este turno. Una desconocida cuenta como bolivianos."""
    _actual.set(codigo if codigo in MONEDAS else "Bs")


def usar_la_de(tenant_id: str) -> None:
    from nova.channel.negocios import registro  # evita import circular

    ajustes, _ = registro().por_tenant.get(tenant_id, (None, None))
    usar(ajustes.moneda if ajustes is not None else None)


def escribir(monto: float | int | None) -> str:
    """«Bs 1.450,00», «$ 99.000», «S/ 1,450.00»."""
    m = actual()
    valor = round(float(monto or 0), 2)
    texto = f"{valor:,.{0 if m.decimales == 0 and valor.is_integer() else 2}f}"
    if not m.coma_de_miles:
        texto = texto.replace(",", "\u0000").replace(".", ",").replace("\u0000", ".")
    return f"{m.simbolo} {texto}"
