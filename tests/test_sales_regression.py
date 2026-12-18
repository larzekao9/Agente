"""Regresión de ventas: presupuesto, comparaciones, referencias y consultas normales."""

from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from nova.arm.schemas import Producto
from nova.execution.compare import compare_reply, is_comparison
from nova.execution.nlu_nlg import is_circular
from nova.orchestration.graph import build_nova_graph
from tests.test_brain import ScriptedBrain, _turn
from tests.test_commerce_flow import FakeArm


def _product(pid: str, name: str, price: float, stock: int, description: str) -> Producto:
    return Producto(
        id=pid,
        nombre=name,
        categoria="Herramientas eléctricas",
        marca="Marca",
        descripcion=description,
        precio_bs=price,
        stock=stock,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    )


BIG = _product("HE-001", "Rotomartillo SDS Plus 800W", 1450, 5, "Para concreto hasta 26 mm.")
SMALL = _product("HE-002", "Rotomartillo SDS Plus 650W", 980, 0, "Trabajo liviano en concreto.")
DRILL = _product("HE-003", "Taladro percutor 13 mm 650W", 420, 13, "Para madera y metal.")
CATALOG = [BIG, SMALL, DRILL]
OFFER = "Te recomiendo el Taladro percutor 13 mm 650W por Bs 420."
LIST = "Tengo Rotomartillo SDS Plus 800W y Taladro percutor 13 mm 650W."


class SalesArm(FakeArm):
    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        if not query:
            return CATALOG
        words = query.lower().split()
        return [p for p in CATALOG if any(w in p.nombre.lower() for w in words)]


def _setup() -> tuple[ScriptedBrain, Any]:
    brain = ScriptedBrain()
    graph = build_nova_graph(gateway=brain, checkpointer=InMemorySaver(), arm=SalesArm())  # type: ignore[arg-type]
    return brain, graph


SEARCH = {"accion": "buscar", "producto": "taladro"}


async def _recommended() -> tuple[ScriptedBrain, Any, Any]:
    brain, graph = _setup()
    first = await _turn(graph, brain, 1, "quiero hacer huecos, tengo 450 bs", SEARCH)
    return brain, graph, first


async def test_recommendation_stays_within_the_budget() -> None:
    _, _, first = await _recommended()
    assert "420.00" in first["reply_text"]
    assert "1450" not in first["reply_text"]


@pytest.mark.parametrize(
    "question",
    [
        "¿por qué ese y no el de 800?",
        "¿qué diferencia tiene con el rotomartillo de 800W?",
        "¿no es mejor el de 800 por tener más potencia?",
    ],
)
async def test_comparisons_explain_price_and_budget(question: str) -> None:
    brain, graph, _ = await _recommended()
    r = await _turn(graph, brain, 2, question, SEARCH)
    assert r["route_reason"] == "comparison"
    assert "Bs 1030.00 más" in r["reply_text"]
    assert "pasa por Bs 1000.00" in r["reply_text"]
    assert "más potente" not in r["reply_text"]


async def test_why_without_naming_another_one() -> None:
    brain, graph, _ = await _recommended()
    r = await _turn(graph, brain, 2, "¿y por qué me recomendaste ese?", SEARCH)
    assert "Te propuse Taladro" in r["reply_text"]
    assert "te sobran Bs 30.00" in r["reply_text"]


async def test_two_possible_alternatives_ask_which_one() -> None:
    brain, graph, _ = await _recommended()
    r = await _turn(graph, brain, 2, "¿por qué no un rotomartillo?", SEARCH)
    assert "¿Cuál comparo" in r["reply_text"]
    assert "800W" in r["reply_text"] and "650W" in r["reply_text"]


async def test_a_second_comparison_keeps_the_same_recommendation() -> None:
    brain, graph, _ = await _recommended()
    await _turn(graph, brain, 2, "¿por qué no el de 800?", SEARCH)
    r = await _turn(graph, brain, 3, "¿y por qué no el rotomartillo de 650?", SEARCH)
    assert "Bs 560.00 más" in r["reply_text"]
    assert "está agotado" in r["reply_text"]


@pytest.mark.parametrize(
    "question",
    [
        "¿cuánto cuesta el primero?",
        "¿hay stock del primero?",
        "¿qué características tiene el primero?",
    ],
)
async def test_plain_questions_still_resolve_the_reference(question: str) -> None:
    brain, graph, _ = await _recommended()
    r = await _turn(graph, brain, 2, question, SEARCH)
    assert r["route_reason"] == "product_reference_info"


def test_it_compares_two_named_products_after_a_list() -> None:
    found = compare_reply(
        CATALOG,
        question="¿diferencia entre el rotomartillo de 800 y el taladro?",
        last_reply=LIST,
        budget=None,
    )
    assert found is not None
    assert "Te propuse" not in found[0]
    assert {420.0, 1450.0, 1030.0} <= found[1]


def test_without_a_clear_recommendation_it_does_not_invent_one() -> None:
    assert compare_reply(CATALOG, question="¿por qué ese?", last_reply=LIST, budget=None) is None


def test_more_power_is_recognised_as_a_comparison() -> None:
    assert is_comparison("¿el de 800 no es mejor por más potencia?")
    assert compare_reply(CATALOG, question="¿es mejor?", last_reply=OFFER, budget=None) is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Por eso te recomendé la opción anterior.", True),
        ("Como te dije, la opción anterior.", True),
        ("Por eso te lo recomendé: cuesta Bs 420.", False),
        ("El taladro cuesta Bs 420.", False),
    ],
)
def test_circular_answers_are_detected(reply: str, expected: bool) -> None:
    assert is_circular(reply) is expected
