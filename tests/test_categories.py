"""Preguntar por categorías y elegir una."""

import pytest

from nova.execution.categories import asks_categories, category_menu, chosen_category
from nova.execution.choices import interactive_payload, tapped_text

MENU = category_menu(["Cerrajería", "Herramientas eléctricas", "Plomería"])


@pytest.mark.parametrize(
    "said",
    [
        "cuales son tus categorias",
        "cuales\nson tu\ns categorias",
        "¿Qué categorías tienen?",
        "categorias",
        "que tipos de productos venden",
    ],
)
def test_question_about_categories(said: str) -> None:
    assert asks_categories(said)


@pytest.mark.parametrize("said", ["tienen bisagras?", "política de devoluciones", "catalogo"])
def test_other_questions(said: str) -> None:
    assert not asks_categories(said)


@pytest.mark.parametrize("said", ["2", "la 2", "herramientas electricas", "quiero ver plomería"])
def test_choosing_a_category(said: str) -> None:
    expected = "Plomería" if "plomer" in said else "Herramientas eléctricas"
    assert chosen_category(said, MENU) == expected


def test_nothing_is_chosen_without_the_menu_or_out_of_range() -> None:
    assert chosen_category("2", "¿En qué te ayudo?") is None
    assert chosen_category("9", MENU) is None


def test_categories_can_be_tapped() -> None:
    result = interactive_payload(MENU)
    assert result is not None
    rows = result[1]["sections"][0]["rows"]
    assert chosen_category(tapped_text(rows[1]["id"]) or "", MENU) == "Herramientas eléctricas"
