"""Memoria compartida y revisión de la salida."""

from nova.context.transcript import customer_said, recall
from nova.execution.brain import Action, correct_actions
from nova.execution.commerce_flow import stated_delivery
from nova.execution.reply_review import (
    denies_what_it_shows,
    off_context,
    practical_intro,
    price_changes,
    tidy_reply,
)


def _talk(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"role": role, "content": content} for role, content in pairs]


def test_recall_brings_back_what_was_said_long_ago() -> None:
    talk = _talk(("user", "busco un candado para mi porton"), ("assistant", "Candado Bs 75"))
    talk += _talk(*[("user", f"otra cosa {i}") for i in range(20)])
    lines = recall(talk, "y el candado que vimos?")
    assert lines[0].startswith("user: busco un candado")
    assert len(lines) <= 12
    assert recall(talk, "lo que te dije al principio")[0].startswith("user: busco un candado")
    assert not any("porton" in line for line in recall(talk, "a que hora atienden"))


def test_everything_the_customer_told_fits_in_a_budget() -> None:
    talk = _talk(*[("user", f"mensaje numero {i} " + "x" * 80) for i in range(100)])
    said = customer_said(talk, budget=900)
    assert len(said) <= 960
    assert said.startswith("mensaje numero 0 ") and "mensaje numero 99 " in said


def test_reply_keeps_the_question_to_answer_at_the_end() -> None:
    reply = (
        "Armé tu pedido:\n- 1 × Candado (Bs 75.00 c/u)\n¿Confirmas el pedido?\n\n"
        "Atendemos de 8:00 a 18:30."
    )
    assert tidy_reply(reply, already_talking=True).split("\n\n")[0].startswith("Atendemos")


def test_no_greeting_in_the_middle_of_a_talk() -> None:
    reply = "¡Hola! Bienvenido a Tornillo. ¿En qué te ayudo hoy?\n\nAtendemos de 8:00 a 18:30."
    assert tidy_reply(reply, already_talking=True) == "Atendemos de 8:00 a 18:30."
    assert tidy_reply("¡Hola! Sí tenemos candados.", already_talking=True) == "Sí tenemos candados."
    assert tidy_reply("¡Hola! ¿En qué te ayudo?", already_talking=True).startswith("¡Hola!")


def test_no_repeated_blocks_and_filler_only_when_nothing_else_asks() -> None:
    reply = "Abrimos a las 8.\n\nAbrimos a las 8.\n\n¿Te ayudo con algo más?"
    assert tidy_reply(reply, already_talking=False).count("Abrimos") == 1
    assert "algo más" in tidy_reply(reply, already_talking=False)
    asked = "¿Cómo lo quieres, recojo o delivery?\n\n¿Te ayudo con algo más?"
    assert "algo más" not in tidy_reply(asked, already_talking=False)


def test_a_changed_price_is_said_out_loud() -> None:
    talk = _talk(("assistant", "- Candado de acero 50 mm (CE-002): Bs 75.00"))
    now = "- 2 × Candado de acero 50 mm (Bs 80.00 c/u)"
    assert "antes Bs 75.00, ahora Bs 80.00" in price_changes(now, talk)
    assert price_changes("- Candado de acero 50 mm (CE-002): Bs 75.00", talk) == ""


def test_model_text_cannot_bring_things_nobody_mentioned() -> None:
    vocabulary = {"candado", "pintura", "taladro"}
    context = "quiero dos candados"
    written = "Claro, el candado y un taladro"
    assert off_context(written, context=context, vocabulary=vocabulary) == ["taladro"]
    assert not off_context("Tus candados están listos", context=context, vocabulary=vocabulary)
    assert denies_what_it_shows("No tenemos candados", has_products=True)
    assert not denies_what_it_shows("No tenemos pan", has_products=False)


def test_delivery_already_said_is_not_asked_again() -> None:
    assert stated_delivery(["quiero 1 bisagra para recoger"]) == "recojo"
    assert stated_delivery(["mandamelo a mi casa", "y pintura"]) == "delivery"
    assert stated_delivery(["hacen delivery?"]) is None
    assert stated_delivery(["para recoger", "mejor con delivery"]) == "delivery"


def test_asking_the_total_is_not_searching_a_product() -> None:
    actions = [Action(accion="buscar", producto="precio"), Action(accion="horario")]
    fixed = correct_actions(actions, "cuanto seria todo y a que hora cierran?")
    assert [a.accion for a in fixed] == ["ver_carrito", "horario"]


def test_intro_without_content_is_dropped() -> None:
    assert practical_intro("Perfecto, entiendo. ¿Quieres más detalles?") == ""
    assert practical_intro("Para ese portón te sirve este.") == "Para ese portón te sirve este."


def test_offering_to_show_what_is_already_shown_is_dropped() -> None:
    reply = "Sí hay. ¿Te gustaría ver las opciones?\n\nProductos disponibles:\n- Bisagra: Bs 15.00"
    tidy = tidy_reply(reply, already_talking=True)
    assert "opciones" not in tidy and tidy.endswith("¿Cuál te interesa?")


def test_total_question_drops_a_made_up_search() -> None:
    actions = [Action(accion="horario"), Action(accion="buscar", producto="forma de pago")]
    fixed = correct_actions(actions, "cuanto seria todo y a que hora cierran?")
    assert [a.accion for a in fixed][0] == "ver_carrito"
    assert "buscar" not in [a.accion for a in fixed]


def test_closing_time_is_not_a_location_question() -> None:
    actions = [Action(accion="horario"), Action(accion="ubicacion")]
    assert [a.accion for a in correct_actions(actions, "a que hora cierran?")] == ["horario"]
    both = correct_actions(actions, "a que hora cierran y donde estan?")
    assert [a.accion for a in both] == ["horario", "ubicacion"]


def test_empty_acknowledgement_above_a_list_is_dropped() -> None:
    reply = "¡Perfecto! ¿Te interesa?\n\nProductos disponibles:\n- Pintura: Bs 185.00"
    assert tidy_reply(reply, already_talking=True).startswith("Productos disponibles:")
