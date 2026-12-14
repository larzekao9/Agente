"""Fallos vistos en el simulador: listas, borrar del carrito y preguntas sobre la charla."""

import pytest

from nova.execution.brain import Action, _removal_targets, awaits_answer
from nova.execution.chat_questions import HELP_REPLY, about_the_chat
from nova.execution.choices import expand_numbers
from nova.execution.postsale_flow import asks_all_policies

LISTED = "1. Llave de paso (PL-001): Bs 38.00\n2. Codo PVC (PL-002): Bs 3.00"
LINES = [{"id": "PL-001", "nombre": "Llave de paso"}, {"id": "PL-002", "nombre": "Codo PVC"}]


def test_a_list_number_sent_with_another_question() -> None:
    assert expand_numbers("1\nq caracteristicas tiene?", LISTED) == (
        "Llave de paso\nq caracteristicas tiene?"
    )


def test_removing_without_saying_the_line() -> None:
    remove = Action(accion="quitar")
    assert _removal_targets(remove, "borralo", LINES[:1]) == LINES[:1]
    assert _removal_targets(remove, "borralo", LINES) == []
    assert _removal_targets(remove, "quita el codo", LINES) == LINES[1:]
    assert _removal_targets(remove, "borra todo el carrito", LINES) == LINES
    assert _removal_targets(remove, "quita el martillo", LINES[:1]) == []


def test_yes_without_delivery_asks_again() -> None:
    cart = {"lineas": LINES[:1], "entrega": None}
    assert awaits_answer("si", cart)
    assert not awaits_answer("no todavia", cart)


def test_questions_about_the_chat() -> None:
    assert about_the_chat("en que me podes ayudar?", []) == HELP_REPLY
    said = [{"role": "user", "content": "cual es el clima?"}]
    reply = about_the_chat("q te pregunte antes?".replace("q ", "que "), said)
    assert reply and "cual es el clima?" in reply
    assert about_the_chat("en que me puedes ayudar con la pintura", []) is None


@pytest.mark.parametrize("text", ["qe politcas tienes>'", "que politicas tienen?"])
def test_asking_for_all_policies(text: str) -> None:
    assert asks_all_policies(text)
    assert not asks_all_policies("politica de devoluciones")
