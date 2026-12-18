"""El modelo decide y el código vigila: aquí el modelo está guionizado, incluso equivocándose."""

from __future__ import annotations

import json
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from nova.execution.brain import (
    Action,
    asked_question,
    correct_actions,
    name_from_seen,
    said_quantity,
)
from nova.execution.nlu_nlg import sold_out_warning, tidy_draft
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from tests.test_commerce_flow import FakeArm


class ScriptedBrain:
    """Devuelve las acciones que indique la prueba; el resto de llamadas, un texto neutro."""

    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        deciding = kwargs.get("json_mode") and "decide" in messages[0].content
        content = json.dumps({"acciones": self.actions}) if deciding else "Claro."
        return ChatResponse(
            content=content,
            model_used="qwen3:8b",
            latency_ms=1,
            prompt_tokens=1,
            completion_tokens=1,
        )


async def _turn(graph: Any, brain: ScriptedBrain, n: int, text: str, *actions: dict) -> Any:
    brain.actions = list(actions)
    return await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="brain",
        customer_id="u",
        user_input=text,
        resource_id="wa:+59170000001",
        message_id=f"b{n}",
    )


def _setup() -> tuple[FakeArm, ScriptedBrain, Any]:
    arm, brain = FakeArm(), ScriptedBrain()
    graph = build_nova_graph(gateway=brain, checkpointer=InMemorySaver(), arm=arm)  # type: ignore[arg-type]
    return arm, brain, graph


def _lines(result: Any) -> list[int]:
    return [ln["cantidad"] for ln in (result.get("pending_cart") or {}).get("lineas", [])]


async def test_model_drives_the_cart_until_confirmation() -> None:
    arm, brain, graph = _setup()
    add = {"accion": "agregar", "producto": "martillo", "cantidad": 2}
    r = await _turn(graph, brain, 1, "ponme 2 martillos", add)
    assert _lines(r) == [2]

    change = {"accion": "cambiar_cantidad", "numero": 1, "cantidad": 3}
    r = await _turn(graph, brain, 2, "mejor que sean 3", change)
    assert _lines(r) == [3]

    r = await _turn(graph, brain, 3, "lo recojo", {"accion": "entrega", "modo": "recojo"})
    assert "Confirmas" in r["reply_text"] and arm.orders == []

    await _turn(graph, brain, 4, "si, confirmo", {"accion": "confirmar"})
    assert len(arm.orders) == 1


async def test_model_cannot_create_an_order_on_its_own() -> None:
    arm, brain, graph = _setup()
    await _turn(
        graph, brain, 1, "quiero 2 martillos", {"accion": "agregar", "producto": "martillo"}
    )
    confirm = {"accion": "confirmar"}
    await _turn(graph, brain, 2, "si", confirm)  # todavía no se preguntó
    await _turn(graph, brain, 3, "lo recojo", {"accion": "entrega", "modo": "recojo"})
    await _turn(graph, brain, 4, "no, todavia no", confirm)
    await _turn(graph, brain, 5, "y si llueve?", confirm)
    assert arm.orders == []


async def test_model_cannot_add_what_the_customer_never_mentioned() -> None:
    _, brain, graph = _setup()
    add = {"accion": "agregar", "producto": "martillo", "cantidad": 1}
    r = await _turn(graph, brain, 1, "que calor hace hoy", add)
    assert not r.get("pending_cart")


async def test_greeting_label_is_ignored_for_a_non_greeting() -> None:
    _, brain, graph = _setup()
    r = await _turn(graph, brain, 1, "pollo?", {"accion": "saludo"})
    assert r["route_reason"] == "conversar"


def test_gender_does_not_hide_the_product_the_customer_points_at() -> None:
    seen = [{"nombre": "Pintura látex blanco mate"}, {"nombre": "Esmalte negro"}]
    assert name_from_seen("la blanca", seen) == "Pintura látex blanco mate"
    assert name_from_seen("azul", seen) == "azul"


async def test_a_stray_no_does_not_empty_the_cart() -> None:
    _, brain, graph = _setup()
    await _turn(graph, brain, 1, "quiero una pintura", {"accion": "agregar", "producto": "pintura"})
    await _turn(graph, brain, 2, "que calor", {"accion": "conversar"})
    r = await _turn(graph, brain, 3, "no", {"accion": "conversar"})
    assert r["pending_cart"]["disambiguation"]


def test_a_sold_out_product_is_never_recommended_silently() -> None:
    listing = "- Rotomartillo 650W (HE-002): Bs 980.00 — agotado\n- Taladro (HE-003): Bs 420.00"
    assert "agotado" in sold_out_warning("Te conviene el HE-002.", listing)
    assert sold_out_warning("El HE-002 está agotado.", listing) == ""
    assert sold_out_warning("Te conviene el Taladro.", listing) == ""


async def test_comparing_uses_what_was_shown_instead_of_searching_the_words() -> None:
    arm, brain, graph = _setup()
    await _turn(graph, brain, 1, "tenes pintura?", {"accion": "buscar", "producto": "pintura"})
    search = {"accion": "buscar", "producto": "diferencia"}
    r = await _turn(graph, brain, 2, "diferencia entre los dos", search)
    assert r["route_reason"] == "aconsejar"
    assert "No encontré" not in r["reply_text"] and arm.orders == []


def test_an_answer_to_the_use_question_is_advice() -> None:
    asked = asked_question("Tengo dos. ¿Para qué lo necesitas?")
    got = correct_actions([Action(accion="buscar")], "para poner tornillos", asked, seen=True)
    assert got[0].accion == "aconsejar"
    got = correct_actions([Action(accion="buscar")], "tenes clavos?", asked, seen=True)
    assert got[0].accion == "buscar"


def test_the_650w_alone_still_counts_as_sold_out() -> None:
    listing = "- Roto SDS 800W (HE-001): Bs 1450.00\n- Roto SDS 650W (HE-002): Bs 980.00 — agotado"
    assert "agotado" in sold_out_warning("El 650W sirve para trabajo liviano.", listing)


def test_the_quantity_the_customer_wrote_wins() -> None:
    assert said_quantity("dame 3") == 3
    assert said_quantity('quiero 2 pares de bisagra de 3"') == 2
    assert said_quantity("el de 800") == 0 and said_quantity("un taladro de 650W") == 0
    assert said_quantity("Bisagra (BI-001): Bs 15.00 y dame 2 pares") == 2


def test_the_written_sentence_does_not_repeat_the_list_below() -> None:
    block = (
        'Productos disponibles:\n- Bisagra de acero 3" (par) (BI-001): Bs 15.00\n'
        "  Para puertas. Se vende por par."
    )
    draft = (
        "Sí, tenemos bisagras. Te muestro las que tenemos disponibles:\n"
        '- Bisagra de acero 3" (par) (BI-001): Bs 15.00'
    )
    assert tidy_draft(draft, [block]) == "Sí, tenemos bisagras."
    assert tidy_draft("Abrimos a las 8:00. La blanca cuesta Bs 15.00.", [block]) == (
        "Abrimos a las 8:00."
    )


def test_it_does_not_ask_how_to_deliver_before_there_is_a_cart() -> None:
    draft = "El taladro te sirve. ¿Quieres que te lo envíe o lo recolectes?"
    assert tidy_draft(draft, []) == "El taladro te sirve."
    assert tidy_draft("Sí, hacemos delivery a Zona Sur.", []) == "Sí, hacemos delivery a Zona Sur."


async def test_why_not_the_other_one_is_compared_and_not_just_priced() -> None:
    arm, brain, graph = _setup()
    await _turn(graph, brain, 1, "tenes pintura?", {"accion": "buscar", "producto": "pintura"})
    search = {"accion": "buscar", "producto": "pintura"}
    r = await _turn(graph, brain, 2, "¿por qué esa y no la otra?", search)
    assert r["route_reason"] == "comparison"


async def test_the_comparison_reply_is_written_by_code() -> None:
    arm, brain, graph = _setup()
    search = {"accion": "buscar", "producto": "martillo"}
    await _turn(graph, brain, 1, "busco un martillo, maximo 90 bs", search)
    r = await _turn(graph, brain, 2, "¿por qué ese y no los clavos de 2 pulgadas?", search)
    assert r["model_used"] == "code:flow"
    assert "Bs 62.50 menos" in r["reply_text"]
