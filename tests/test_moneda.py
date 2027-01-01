"""El agente habla y se revisa en la moneda de cada negocio."""

from __future__ import annotations

import asyncio

import pytest

from nova.agente import hechos, moneda, vistas
from nova.channel import negocios
from nova.channel.negocios import AjustesNegocio, Registro
from nova.execution.output_verifier import extract_monetary_amounts


@pytest.mark.parametrize(
    ("codigo", "monto", "texto"),
    [
        ("Bs", 1450, "Bs 1.450,00"),
        ("COP", 99000, "$ 99.000"),
        ("COP", 1450.5, "$ 1.450,50"),
        ("PEN", 1450.5, "S/ 1,450.50"),
        ("PYG", 1234567, "₲ 1.234.567"),
        ("USD", 1450, "US$ 1,450.00"),
        (None, 5, "Bs 5,00"),
        ("XXX", 5, "Bs 5,00"),
    ],
)
def test_escribe_como_en_el_pais(codigo: str | None, monto: float, texto: str) -> None:
    moneda.usar(codigo)
    try:
        assert vistas.bs(monto) == texto
    finally:
        moneda.usar(None)


@pytest.mark.parametrize("codigo", sorted(moneda.MONEDAS))
def test_los_precios_escritos_se_pueden_revisar(codigo: str) -> None:
    """Lo que impide inventar precios tiene que reconocerlos en cualquier moneda."""
    moneda.usar(codigo)
    try:
        frase = f"Le cuesta {vistas.bs(99000)} en total"
        assert [n for _, n in hechos.montos(frase)] == [99000.0], frase
    finally:
        moneda.usar(None)


def test_el_verificador_lee_pesos() -> None:
    assert extract_monetary_amounts("Vale $ 99.000 o 45.000 pesos") == ["99000.00", "45000.00"]


async def test_dos_negocios_a_la_vez_no_se_mezclan() -> None:
    previo = negocios.registro()
    negocios.fijar_registro(
        Registro(
            por_tenant={
                "co": (AjustesNegocio(moneda="COP"), None),
                "bo": (AjustesNegocio(), None),
            }
        )
    )

    async def turno(tenant: str) -> str:
        moneda.usar_la_de(tenant)
        await asyncio.sleep(0.01)
        return vistas.bs(20000)

    try:
        r = await asyncio.gather(*(turno(t) for t in ("co", "bo", "co", "sin-ajustes")))
        assert r == ["$ 20.000", "Bs 20.000,00", "$ 20.000", "Bs 20.000,00"]
    finally:
        negocios.fijar_registro(previo)
