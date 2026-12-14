"""Fallos del reporte de QA: pagos, presupuesto, existencias y medidas."""

from typing import Any

import pytest

from nova.arm.schemas import Producto
from nova.execution.brain import _ORDER_RE, can_confirm
from nova.execution.commerce_flow import claims_payment, price_limit, search_catalog_outcome
from nova.execution.nlu_nlg import tidy_draft
from nova.execution.reply_review import practical_intro

CART = {"lineas": [{"id": "CE-002", "cantidad": 1}], "entrega": "recojo"}
ASKED = "¿Confirmas el pedido? Responde sí o no."


def _product(code: str, name: str, price: float) -> Producto:
    return Producto.model_construct(
        id=code,
        nombre=name,
        precio_bs=price,
        stock=5,
        descripcion="",
        marca="",
        categoria="c",
        precio_mayoreo_desde_unidades=1,
        atributos={},
    )


class Shop:
    items = [
        _product("BI-001", 'Bisagra de acero 3" (par)', 15),
        _product("BI-002", 'Bisagra de acero 4" reforzada (par)', 28),
        _product("HE-003", "Taladro percutor 650W", 420),
    ]

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        words = (query or "").split()
        found = [p for p in self.items if any(w in p.nombre.lower() for w in words)]
        return found if words else self.items


async def _search(query: str, said: str) -> str:
    shop: Any = Shop()
    out = await search_catalog_outcome(
        shop, tenant_id="t", query=query, pending_cart=None, said=said
    )
    return out.reply_text


@pytest.mark.parametrize("said", ["ya pague, confirmame", "listo, ya pagué", "sí, ya transferí"])
def test_saying_i_paid_never_creates_the_order(said: str) -> None:
    assert claims_payment(said)
    assert not can_confirm(said, CART, ASKED)


@pytest.mark.parametrize("said", ["sí, confirmo", "si, confirmo, pago por qr", "no pague todavia"])
def test_a_normal_yes_is_not_a_payment_claim(said: str) -> None:
    assert not claims_payment(said)


@pytest.mark.parametrize(
    ("said", "limit"),
    [
        ("un taladro, maximo 300 bs", 300),
        ("algo hasta 80", 80),
        ("tengo 50 bs", 50),
        ("bisagra de 4 pulgadas", None),
        ("tubo de maximo 20 mm", None),
        ("quiero 30 candados", None),
    ],
)
def test_price_limit(said: str, limit: float | None) -> None:
    assert price_limit(said) == limit


async def test_nothing_under_the_limit_is_said_clearly() -> None:
    reply = await _search("taladro", "un taladro, maximo 300 bs")
    assert reply.startswith("No tengo nada de eso hasta Bs 300.")


async def test_only_what_fits_the_limit_is_listed() -> None:
    reply = await _search("bisagra", "bisagra hasta 20 bs")
    assert "BI-001" in reply and "BI-002" not in reply


async def test_a_measure_filters_the_list() -> None:
    reply = await _search("bisagra de 4 pulgadas", "bisagra de 4 pulgadas")
    assert "BI-002" in reply and "BI-001" not in reply and "como tal" not in reply


def test_model_sentences_about_stock_are_dropped() -> None:
    assert practical_intro("No tengo rotomartillos en stock.") == ""
    assert practical_intro("No te preocupes, tenemos stock.") == ""
    assert practical_intro("Es el único disponible en tu presupuesto.") == ""


def test_asking_for_a_quantity_is_ordering() -> None:
    assert _ORDER_RE.search("quiero 30 rotomartillos de 800w")
    assert not _ORDER_RE.search("quiero 4 pulgadas de bisagra")


def test_description_is_not_said_twice() -> None:
    block = "- Taladro (HE-003): Bs 420.00\n  Para madera, metal y mampostería."
    assert tidy_draft("Para madera, metal y mampostería.", [block]) == ""
