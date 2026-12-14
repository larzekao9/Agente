import pytest

from nova.arm.schemas import Producto
from nova.execution.compare import compare_reply, customer_budget, is_comparison


def _product(pid: str, name: str, price: float, stock: int = 5) -> Producto:
    return Producto.model_construct(
        id=pid, nombre=name, precio_bs=price, stock=stock, descripcion=f"Descripción de {name}."
    )


DRILL = _product("HE-003", "Taladro percutor 13 mm 650W", 420)
BIG = _product("HE-001", "Rotomartillo SDS Plus 800W", 1450)
SMALL = _product("HE-002", "Rotomartillo SDS Plus 650W", 980, stock=0)
GRINDER = _product("HE-004", 'Amoladora angular 4 1/2" 850W', 560)
ALL = [DRILL, SMALL, GRINDER, BIG]
OFFER = "Te recomiendo el Taladro percutor 13 mm 650W por Bs 420. ¿Te ayudo con algo más?"


@pytest.mark.parametrize(
    "text",
    [
        "¿Por qué esa y no el rotomartillo de 800 W?",
        "¿por qué me recomendaste ese?",
        "¿qué diferencia hay con el de 800?",
        "¿no es mejor que ese el rotomartillo?",
    ],
)
def test_comparisons_are_recognised(text: str) -> None:
    assert is_comparison(text)


@pytest.mark.parametrize(
    "text",
    ["¿Cuánto cuesta el primero?", "¿Hay stock del segundo?", "¿Qué trae el de 800W?"],
)
def test_plain_questions_are_not_comparisons(text: str) -> None:
    assert not is_comparison(text)


def test_it_explains_the_choice_with_price_and_budget() -> None:
    found = compare_reply(
        ALL,
        question="¿Por qué esa y no el rotomartillo de 800 W?",
        last_reply=OFFER,
        budget=customer_budget(["Máximo 450 Bs.", "¿Por qué esa y no la otra?"]),
    )
    assert found is not None
    reply, amounts = found
    assert "Bs 1030.00 más" in reply
    assert "pasa por Bs 1000.00" in reply
    assert {420.0, 1450.0, 450.0, 1030.0, 1000.0} <= amounts


def test_without_budget_it_asks_instead_of_deciding() -> None:
    found = compare_reply(ALL, question="¿por qué no el de 800?", last_reply=OFFER, budget=None)
    assert found is not None
    assert "¿Para qué trabajo" in found[0]


@pytest.mark.parametrize(
    ("question", "last_reply"),
    [
        ("¿por qué no la sierra?", "Te recomiendo una."),  # no hay con qué comparar
        ("¿por qué no el de 800?", "Tenemos varias opciones."),  # no se recomendó ninguno
    ],
)
def test_it_does_not_guess(question: str, last_reply: str) -> None:
    assert compare_reply(ALL, question=question, last_reply=last_reply, budget=450) is None
