"""Fase 4: posventa por código (cancelar, devolver, escalar, políticas) con ARM simulado."""

from types import SimpleNamespace

from langgraph.checkpoint.memory import InMemorySaver

from nova.orchestration.graph import build_nova_graph
from tests.test_commerce_flow import FakeArm, StubGateway, _turn


async def _graph_with_order(paid: bool = False) -> tuple[object, FakeArm]:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, "quiero 1 martillo", 1, cid="pv")
    await _turn(graph, "lo recojo", 2, cid="pv")
    r = await _turn(graph, "sí", 3, cid="pv")
    assert "P-0001" in r["reply_text"]
    if paid:
        arm.paid.add("P-0001")
    return graph, arm


async def test_cancel_needs_explicit_confirmation() -> None:
    graph, arm = await _graph_with_order()
    r = await _turn(graph, "quiero cancelar mi pedido", 4, cid="pv")
    assert "P-0001" in r["reply_text"] and "Confirmas" in r["reply_text"]
    assert arm.cancelled == []
    r = await _turn(graph, "sí", 5, cid="pv")
    assert arm.cancelled == ["P-0001"] and "Cancelé el pedido P-0001" in r["reply_text"]


async def test_cancel_denied_changes_nothing() -> None:
    graph, arm = await _graph_with_order()
    await _turn(graph, "cancela el pedido P-0001", 4, cid="pv")
    r = await _turn(graph, "no", 5, cid="pv")
    assert arm.cancelled == [] and "no hice ningún cambio" in r["reply_text"]


async def test_return_asks_reason_then_registers_without_promising_approval() -> None:
    graph, arm = await _graph_with_order(paid=True)
    r = await _turn(graph, "quiero devolver el martillo", 4, cid="pv")
    assert "motivo" in r["reply_text"] and arm.returns == []
    r = await _turn(graph, "vino con el mango roto", 5, cid="pv")
    assert len(arm.returns) == 1 and arm.returns[0]["order_code"] == "P-0001"
    assert arm.returns[0]["items"] == [("MART-01", 1)]
    assert "todavía no está aprobada" in r["reply_text"]


async def test_return_of_unpaid_order_is_not_offered() -> None:
    graph, arm = await _graph_with_order(paid=False)
    r = await _turn(graph, "quiero devolver el martillo", 4, cid="pv")
    assert arm.returns == [] and "No encontré pedidos pagados" in r["reply_text"]


async def test_discount_wholesale_and_claims_escalate_to_a_person() -> None:
    for n, texto in enumerate(
        ["me haces un descuento?", "quiero comprar al por mayor", "tengo un reclamo"], start=1
    ):
        arm = FakeArm()
        graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
        r = await _turn(graph, texto, n, cid=f"esc{n}")
        assert "persona" in r["reply_text"]
        assert len(arm.human_requests) == 1 and arm.orders == []
        assert r.get("handoff_requested") in (True, None)


async def test_policy_answer_comes_from_arm_and_unknown_is_not_invented() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "¿tienen garantía?", 1, cid="pol")
    assert "No tengo ese dato" in r["reply_text"]
    arm.policies = [
        SimpleNamespace(titulo="Garantía", texto="Todos los productos tienen 12 meses de garantía.")
    ]
    r = await _turn(graph, "¿qué garantía tienen?", 2, cid="pol")
    assert "12 meses" in r["reply_text"]


CAMBIOS = SimpleNamespace(
    titulo="Cambios y devoluciones",
    texto=(
        "Se aceptan cambios dentro de los 7 días corridos desde la compra, con el producto "
        "sin uso y el comprobante. Si el producto llegó dañado, avise dentro de las 48 horas "
        "y una persona del equipo resuelve."
    ),
)
ENVIOS = SimpleNamespace(
    titulo="Envíos y recojo",
    texto=(
        "Hacemos delivery en Centro (Bs 10), Zona Norte (Bs 20) y Zona Sur (Bs 20). "
        "También puede recoger en tienda sin costo. El pedido se prepara una vez validado el pago."
    ),
)


async def _policy_reply(question: str, policies: list[SimpleNamespace]) -> str:
    arm = FakeArm()
    arm.policies = policies
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, question, 1, cid="pol-guard")
    return str(r["reply_text"])


async def test_delivery_question_answers_with_real_policy_not_llm() -> None:
    for q in ("hacen delivery?", "¿Tienen delivery?", "cuánto cuesta el envío"):
        reply = await _policy_reply(q, [ENVIOS])
        assert "Zona Norte (Bs 20)" in reply, q


async def test_policy_unrelated_to_topic_is_not_used_as_answer() -> None:
    # El ARM (búsqueda léxica) devuelve «Cambios» por compartir «horas» / «aceptan».
    for q in ("a qué hora abren", "aceptan pago por QR?", "cuál es su horario de atención"):
        reply = await _policy_reply(q, [CAMBIOS])
        assert "No tengo ese dato" in reply, q
        assert "7 días" not in reply, q


async def test_policy_with_matching_topic_is_still_answered() -> None:
    horario = SimpleNamespace(titulo="Horario", texto="Abrimos de lunes a sábado de 9:00 a 19:00.")
    assert "lunes a sábado" in await _policy_reply("a qué hora abren", [CAMBIOS, horario])
    assert "7 días" in await _policy_reply("política de cambios", [CAMBIOS])


async def test_return_policy_question_is_not_a_return_request() -> None:
    for q in (
        "cuál es su política de devoluciones",
        "se aceptan devoluciones?",
        "cómo funciona la devolución",
    ):
        reply = await _policy_reply(q, [CAMBIOS])
        assert "Se aceptan cambios dentro de los 7 días" in reply, q
        assert "pedidos pagados" not in reply, q


async def test_real_return_request_still_starts_the_return_flow() -> None:
    arm = FakeArm()
    arm.policies = [CAMBIOS]
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "quiero devolver mi pedido P-0001", 1, cid="ret-real")
    assert "Se aceptan cambios dentro de los 7 días" not in r["reply_text"]


async def test_cancelling_an_order_does_not_depend_on_the_model() -> None:
    graph, arm = await _graph_with_order()
    r = await _turn(graph, "cancela mi pedido", 4, cid="pv")
    assert "¿Confirmas que quieres cancelar el pedido P-0001?" in r["reply_text"]
    assert arm.cancelled == []
