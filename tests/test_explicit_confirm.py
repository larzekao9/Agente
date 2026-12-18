"""Una confirmación clara crea el pedido aunque antes se haya preguntado otra cosa."""

import pytest

from nova.execution.brain import can_confirm, is_explicit_confirm
from nova.execution.nlu_nlg import _FAKE_STEP_RE

CART = {"lineas": [{"id": "A", "cantidad": 1}], "entrega": "recojo"}
PAYMENT_REPLY = "Puedes pagar con QR o transferencia. ¿Te ayudo con algo más?"


@pytest.mark.parametrize("text", ["sí, confirmo", "confirmo", "Ok confirmo el pedido"])
def test_explicit_confirmation_after_another_topic(text: str) -> None:
    assert can_confirm(text, CART, PAYMENT_REPLY)


@pytest.mark.parametrize(
    "text", ["sí", "no confirmo", "¿confirmado?", "ya está confirmado mi pago"]
)
def test_other_messages_do_not_confirm_out_of_turn(text: str) -> None:
    assert not can_confirm(text, CART, PAYMENT_REPLY)
    assert not (is_explicit_confirm(text) and can_confirm(text, CART, PAYMENT_REPLY))


def test_no_cart_no_order() -> None:
    assert not can_confirm("sí, confirmo", None, PAYMENT_REPLY)


def test_model_cannot_claim_the_order_step() -> None:
    assert _FAKE_STEP_RE.search("confirme tu pedido. puedes pagar con qr.")
    assert not _FAKE_STEP_RE.search("tu pedido p-0001 ya fue confirmado por el equipo")


@pytest.mark.parametrize("text", ["gracias", "¿cuánto cuesta?", "sí, pero más barato", "no"])
def test_model_cannot_turn_unrelated_message_into_confirmation(text: str) -> None:
    assert not can_confirm(text, CART, "¿Confirmas el pedido?")
