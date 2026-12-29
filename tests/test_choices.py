"""Listas numeradas: elegir escribiendo el número o tocando."""

import pytest

from nova.execution.choices import (
    HOW_MANY,
    added_quantity,
    expand_numbers,
    interactive_payload,
    only_picks,
    tapped,
)

LISTA = (
    "Productos disponibles:\n"
    '1. Bisagra de acero 3" (par) (BI-001): Bs 15.00\n'
    "2. Candado de acero 50 mm (CE-002): Bs 75.00\n"
    "3. Rotomartillo SDS Plus 650W (HE-002): Bs 980.00 — agotado\n"
    "(Te muestro 3 de 20: del 1 al 3. Escribe «más» para ver el resto, o dime qué buscas.)"
)
CANDADO = "Candado de acero 50 mm"


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("2", CANDADO),
        ("el 2", CANDADO),
        ("quiero la opción 2", f"quiero {CANDADO}"),
        ("dame 4 del 2", f"dame 4 de {CANDADO}"),
        ("1 y 2", f'Bisagra de acero 3" (par)\n{CANDADO}'),
    ],
)
def test_number_means_that_product(said: str, expected: str) -> None:
    assert expand_numbers(said, LISTA) == expected


@pytest.mark.parametrize(
    "said", ["quiero 4", "la de 3", "a la 1 paso", "el 9", "mostrame del 11 al 20", "en 2 días"]
)
def test_other_numbers_are_left_alone(said: str) -> None:
    assert expand_numbers(said, LISTA) == said


def test_without_a_product_list_nothing_changes() -> None:
    assert expand_numbers("el 2", "¿En qué le ayudo?") == "el 2"


def test_list_can_be_tapped_and_means_the_product() -> None:
    result = interactive_payload(LISTA)
    assert result is not None
    mode, payload = result
    rows = payload["sections"][0]["rows"]
    assert mode == "list" and payload["text"] == LISTA
    assert [r["title"][:2] for r in rows] == ["1.", "2.", "3."]
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    assert rows[1]["description"].startswith("Bs 75.00")
    assert tapped(rows[1]["id"], LISTA) == (CANDADO, True)


def test_menu_and_yes_no_questions_can_be_tapped() -> None:
    menu = interactive_payload("¿Qué hago?\n1. Continuar con esto\n2. Buscar otra cosa")
    assert menu is not None
    row = menu[1]["sections"][0]["rows"][1]["id"]
    assert tapped(row, menu[1]["text"]) == ("2", False)
    assert tapped(row, "¿Qué producto busca?") == ("Buscar otra cosa", False)
    delivery = interactive_payload("¿Lo recoge en tienda o prefiere delivery?")
    assert delivery is not None
    assert [tapped(b["id"], "")[0] for b in delivery[1]["buttons"]] == [
        "Recojo en tienda",
        "Delivery",
    ]
    assert interactive_payload("Tengo su pedido armado. ¿Lo confirma? Responda sí o no.")
    assert interactive_payload("Abrimos a las 8.") is None


def test_shipping_payment_can_be_tapped_and_is_understood() -> None:
    question = "¿Lo pagas directo al repartidor o prefieres pagarlo con nosotros?"
    result = interactive_payload(question)
    assert result is not None
    direct, store = (tapped(b["id"], "")[0] for b in result[1]["buttons"])
    assert "directo" in direct.lower() or "repartidor" in direct.lower()
    assert "tienda" in store.lower() or "nosotros" in store.lower()


def test_old_menu_row_with_a_product_still_shows_it() -> None:
    menu = interactive_payload('¿Cuál?\n1. Bisagra de acero 3" (par)\n2. Ver otra cosa')
    assert menu is not None
    row = menu[1]["sections"][0]["rows"][0]["id"]
    assert tapped(row, "¿En qué le ayudo?") == ('Bisagra de acero 3" (par)', True)


def test_bare_number_picks_but_words_ask_for_something() -> None:
    assert only_picks("2", LISTA) and only_picks("1 y 2", LISTA)
    assert not only_picks("quiero el 2", LISTA)


def test_number_after_how_many_is_a_quantity() -> None:
    assert expand_numbers("2", f"- Candado (CE-002): Bs 75.00\n{HOW_MANY}") == "quiero 2"


@pytest.mark.parametrize(
    ("said", "quantity"),
    [("agregar 2 pares", 2), ("agrega dos unidades", 2), ("suma una", 1), ("2 más", 2)],
)
def test_adding_more_without_naming_it(said: str, quantity: int) -> None:
    assert added_quantity(said) == quantity


@pytest.mark.parametrize("said", ["agrega 2 candados", "quiero 2", "más", "2"])
def test_not_a_bare_addition(said: str) -> None:
    assert added_quantity(said) is None
