"""Fallos vistos en el simulador: listas, borrar del carrito y preguntas sobre la charla."""

import pytest

from nova.execution.brain import Action, _removal_targets, awaits_answer
from nova.execution.chat_questions import (
    HELP_REPLY,
    OFF_TOPIC_REPLY,
    about_the_chat,
    complaint_reply,
)
from nova.execution.choices import expand_numbers
from nova.execution.postsale_flow import asks_all_policies
from nova.execution.pregunta_abierta import resolve_open_question
from nova.execution.rescate import resolve_product_reference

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
    reply = about_the_chat("q te pregunte antes?", said)
    assert reply and "cual es el clima?" in reply
    assert about_the_chat("en que me puedes ayudar con la pintura", []) is None


@pytest.mark.parametrize("text", ["qe politcas tienes>'", "que politicas tienen?"])
def test_asking_for_all_policies(text: str) -> None:
    assert asks_all_policies(text)
    assert not asks_all_policies("politica de devoluciones")


SEEN = [
    {"id": "PL-001", "nombre": 'Llave de paso de bola 1/2"'},
    {"id": "PL-002", "nombre": 'Llave de paso de bola 3/4"'},
    {"id": "PL-003", "nombre": 'Codo PVC 90° 1/2" presión'},
]


def test_a_quantity_means_the_product_just_shown() -> None:
    assert resolve_product_reference("quiero 1", SEEN, last_focused_id="PL-001") == (SEEN[0], False)
    assert resolve_product_reference("quiero 1", SEEN) == (None, True)


def test_the_name_decides_between_equal_measures() -> None:
    picked = resolve_product_reference("quiero una llave de paso de 1/2", SEEN)
    assert picked == (SEEN[0], False)
    assert resolve_product_reference("dame la de 1/2", SEEN) == (None, True)


def test_a_sum_is_not_answered() -> None:
    assert about_the_chat("cuanto es 2+2?", []) == OFF_TOPIC_REPLY
    assert about_the_chat("cuanto es 2 codos mas 1 llave?", []) is None


PAGE = "1. Bisagra (BI-001): Bs 15.00\n(Te muestro 10 de 20: del 1 al 10. Escribe «más».)"


@pytest.mark.parametrize(
    "text",
    [
        "siguiete lista\nde prodcutos",
        "osea ya me mostraste esa , quierio del 11 al 20",
        "queiroa la sgt\nlista",
        "me estas meintinedo , esa lista , no es el 11 al 20",
        "ver el resto de la lista",
    ],
)
def test_the_next_page_is_understood_with_typos(text: str) -> None:
    answer = resolve_open_question(text, "Disculpa, ¿qué necesitas?", None, PAGE)
    assert answer is not None and (answer.kind, answer.offset) == ("mas", 10)


@pytest.mark.parametrize(
    "text",
    ["cual es el siguiente paso para pagar", "abren del 1 al 5 de enero?", "tienen mas pintura?"],
)
def test_other_messages_do_not_turn_the_page(text: str) -> None:
    assert resolve_open_question(text, "Listo.", None, PAGE) is None


def test_a_range_is_not_read_as_list_numbers() -> None:
    assert expand_numbers("quierio del 1 al 10", PAGE) == "quierio del 1 al 10"
    last = PAGE.replace("del 1 al 10", "del 11 al 20").replace("Escribe «más».", "No hay más.")
    answer = resolve_open_question("la siguiente lista", last, None)
    assert answer is not None and answer.kind == "decir"


def test_a_bare_complaint_is_told_apart() -> None:
    for text in ["esta mal", "nad aque ver", "porqie inventas eso", "me estas meintinedo"]:
        assert complaint_reply(text), text
    for text in ["esta mal, quiero del 11 al 20", "me estas mintiendo , esa lista no es"]:
        assert complaint_reply(text) is None, text


def test_aguarras_no_es_un_precio_en_soles() -> None:
    from nova.execution.output_verifier import extract_monetary_amounts

    listado = "Diluir con aguarrás.\n3. Rodillo de lana: Bs 45.00"
    assert extract_monetary_amounts(listado) == ["45.00"]
    assert extract_monetary_amounts("cuesta S. 30 o $ 5") == ["30.00", "5.00"]


def test_se_puede_repetir_lo_que_dijo_el_cliente() -> None:
    from nova.execution.nlu_nlg import numbers_in, said_in_chat

    said = said_in_chat("cuanto dije?", ["user: mi presupuesto es de 500 bolivianos"])
    assert 500.0 in numbers_in(said)
    assert numbers_in("tubo de 3/4 y 2,5 metros") >= {2.5}
