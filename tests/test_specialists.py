"""Supervisor y especialistas: reparto del trabajo, lista blanca y memoria del cliente."""

from __future__ import annotations

from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from nova.execution.commerce_flow import (
    DENY_RE,
    _match_option_choice,
    add_known_product,
    measures,
    normalize,
    reference_outcome,
    remember_products,
)
from nova.execution.scoped_arm import ScopedOrderSystem, ToolNotAllowedError
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.orchestration.router import is_explicit_handoff
from tests.test_commerce_flow import FakeArm, StubGateway


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("quiero hablar con una persona", True),
        ("necesito hablar con alguien", True),
        ("no quiero hablar con una persona", False),
        ("tienen candados contra robo?", False),
        ("soy consumidor frecuente", False),
        ("la llave inglesa tiene demanda", False),
        ("los voy a demandar por estafa", True),
        # Agente #10: consultas sobre la atención humana no son pedidos.
        ("¿hasta qué hora puedo hablar con un asesor?", False),
        ("¿tienen atención humana los domingos?", False),
        ("¿a qué hora atiende una persona?", False),
        ("¿cuándo puedo hablar con un vendedor?", False),
        ("quiero hablar con una persona, ¿hay alguien?", True),
        ("pásame con un asesor", True),
        ("necesito hablar con alguien ahora", True),
    ],
)
def test_explicit_handoff_only_when_unambiguous(text: str, expected: bool) -> None:
    assert is_explicit_handoff(normalize(text)) is expected


def test_each_specialist_only_reaches_its_own_arm_operations() -> None:
    arm = FakeArm()
    assert ScopedOrderSystem(arm, "ventas").create_order
    for specialist in ("atencion", "pagos", "postventa"):
        with pytest.raises(ToolNotAllowedError):
            _ = ScopedOrderSystem(arm, specialist).create_order  # type: ignore[arg-type]


async def _turn(graph: Any, text: str, n: int) -> dict[str, Any]:
    return await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="sp",
        customer_id="u1",
        user_input=text,
        resource_id="wa:+59170000001",
        message_id=f"wamid.sp.{n}",
    )


async def test_two_questions_use_two_specialists_and_orders_are_remembered() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)

    r = await _turn(graph, "a que hora abren y como puedo pagar?", 1)
    assert r["specialists_used"] == ["atencion", "pagos"]

    await _turn(graph, "Quiero 2 martillos", 2)
    await _turn(graph, "lo recojo en tienda", 3)
    r = await _turn(graph, "sí, confirmo", 4)
    assert r["specialists_used"] == ["ventas"]
    assert r["memory_note"]["entrega_preferida"] == "recojo"
    assert "Martillo" in r["memory_note"]["ultimo_pedido"]


def test_only_a_clear_no_discards_the_order() -> None:
    for text in ("no", "no gracias", "mejor no", "no quiero", "cancelar"):
        assert DENY_RE.match(normalize(text)), text
    for text in ("no esta bien", "no es eso", "no, la otra"):
        assert not DENY_RE.match(normalize(text)), text


def test_size_in_the_name_picks_the_option() -> None:
    options = [
        {"id": "BI-001", "nombre": 'Bisagra de acero 3" (par)'},
        {"id": "BI-002", "nombre": 'Bisagra de acero 4" reforzada (par)'},
    ]
    assert _match_option_choice("la de 3", options) == options[0]
    assert _match_option_choice("el segundo", options) == options[1]


async def test_objecting_keeps_the_cart_and_reports_no_arm_calls() -> None:
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=FakeArm())
    r = await _turn(graph, "Quiero 2 martillos", 1)
    assert "buscar_catalogo" in r["arm_calls"]

    r = await _turn(graph, "no esta bien", 2)
    assert r["pending_cart"] and "cambiar" in r["reply_text"]
    assert r["arm_calls"] == []


ROTOS = [
    {"id": "HE-001", "nombre": "Rotomartillo SDS Plus 800W", "precio_bs": 1450.0, "stock": 6},
    {"id": "HE-002", "nombre": "Rotomartillo SDS Plus 650W", "precio_bs": 980.0, "stock": 0},
]


def test_that_one_asks_unless_the_customer_points_at_it() -> None:
    wanted = [("Rotomartillo SDS Plus 800W", 1)]
    product, question = reference_outcome("te compro ese modelo", wanted, ROTOS, None)
    assert product is None and question and "¿Cuál prefieres" in question.reply_text
    assert "agotado" in question.reply_text

    product, question = reference_outcome("quiero el mas barato", wanted, ROTOS, None)
    assert product == ROTOS[1] and question is None
    product, _ = reference_outcome("dame ese de 800w", wanted, ROTOS, None)
    assert product == ROTOS[0]
    assert reference_outcome("dame la blanca", wanted, ROTOS, None) == (None, None)


async def test_sold_out_is_not_added_and_the_cart_can_be_seen() -> None:
    out = await add_known_product(
        FakeArm(), tenant_id="ferreteria", product=ROTOS[1], cantidad=1, cart=None
    )
    assert out.action == "out_of_stock" and out.pending_cart is None

    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=FakeArm())
    await _turn(graph, "Quiero 2 martillos", 1)
    r = await _turn(graph, "cual era mi carrito", 2)
    assert "sin confirmar" in r["reply_text"] and "2 × Martillo" in r["reply_text"]
    assert r["pending_cart"]["lineas"]


def test_the_800_one_is_found_even_if_only_the_sold_out_one_was_shown_last() -> None:
    seen = remember_products([ROTOS[1]], ROTOS)
    assert [p["id"] for p in seen] == ["HE-002", "HE-001"]
    product, question = reference_outcome("el de 800", [], seen, None)
    assert product == ROTOS[0] and question is None
    product, question = reference_outcome("te compro ese modelo", [], seen, None)
    assert product is None and question and "800W" in question.reply_text


async def test_small_talk_does_not_insist_on_the_pending_cart() -> None:
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=FakeArm())
    await _turn(graph, "Quiero 2 martillos", 1)
    await _turn(graph, "lo recojo en tienda", 2)
    r = await _turn(graph, "que tal el dia", 3)
    assert "Confirmas" not in r["reply_text"]
    assert r["pending_cart"]["lineas"]


async def test_what_the_customer_wanted_is_never_lost() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, "Quiero 2 martillos", 1)
    r = await _turn(graph, "quiero tambien 3 clavos", 2)
    assert len(r["pending_cart"]["lineas"]) == 2

    r = await _turn(graph, "quita los clavos", 3)
    assert [ln["cantidad"] for ln in r["pending_cart"]["lineas"]] == [2]

    r = await _turn(graph, "mejor no", 4)
    assert r["pending_cart"] is None and r["saved_interest"]
    assert "Martillo" in r["memory_note"]["le_interesa"]

    r = await _turn(graph, "cual era mi carrito", 5)
    assert "2 × Martillo" in r["reply_text"] and r["pending_cart"]["lineas"]
    assert arm.orders == []


async def test_a_pending_choice_never_traps_the_chat() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "quiero una pintura", 1)
    assert r["pending_cart"]["disambiguation"]

    r = await _turn(graph, "tenes clavos?", 2)
    assert "Clavos" in r["reply_text"] and "No pude identificar" not in r["reply_text"]
    assert r["pending_cart"]["disambiguation"]

    r = await _turn(graph, "que etsabamos viendo?", 3)
    assert "Pintura" in r["reply_text"] and arm.orders == []


def test_measures_are_not_quantities() -> None:
    assert measures('quiero 2 pares de bisagra de 3"') == {'3"'}
    assert measures("3 pulgadas") == {'3"'} and measures("dame 2 taladros") == set()
