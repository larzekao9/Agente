"""Agente #11: regresiones de los fallos del plan de ventas, sin modelo.

El catálogo copia el de `ferreteria-prueba` (corpus `benchmark_corpus_v1`). El «modelo» es un
guion: decide las acciones que pondría qwen3 y, si la prueba lo pide, redacta una frase con
cifras cruzadas a propósito. Lo que se prueba es la defensa del código, no el texto del modelo.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from nova.arm.schemas import Producto
from nova.execution.commerce_flow import normalize
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, make_thread_id, run_agent_turn
from tests import test_commerce_flow
from tests.test_commerce_flow import FakeArm


def _p(
    pid: str,
    name: str,
    category: str,
    price: float,
    stock: int,
    desc: str,
    *,
    wholesale: float = 0,
    attrs: dict[str, str] | None = None,
) -> Producto:
    return Producto(
        id=pid,
        nombre=name,
        categoria=category,
        marca="Marca",
        descripcion=desc,
        precio_bs=price,
        stock=stock,
        precio_mayoreo_desde_unidades=wholesale,
        atributos=attrs or {},
    )


CATALOG = [
    _p(
        "PI-001",
        "Pintura látex interior blanco mate 4 L",
        "Pinturas",
        185,
        20,
        "Lavable, para interiores, aprox. 40 m² por mano.",
    ),
    _p(
        "PI-002",
        "Esmalte sintético negro brillante 1 L",
        "Pinturas",
        68,
        15,
        "Para metal y madera.",
    ),
    _p(
        "PI-003",
        'Rodillo de lana 9" con bandeja',
        "Pinturas",
        45,
        30,
        "Para pintura látex en paredes y cielos.",
    ),
    _p(
        "CE-002",
        "Candado de acero 50 mm",
        "Cerrajería",
        75,
        40,
        "Arco endurecido, 2 llaves, uso exterior.",
        wholesale=12,
    ),
    _p(
        "HE-001",
        "Rotomartillo SDS Plus 800W",
        "Herramientas eléctricas",
        1450,
        5,
        "Para concreto hasta 26 mm.",
    ),
    _p(
        "HE-002",
        "Rotomartillo SDS Plus 650W",
        "Herramientas eléctricas",
        980,
        0,
        "Concreto y ladrillo en trabajo liviano, brocas hasta 20 mm.",
    ),
    _p(
        "HE-003",
        "Taladro percutor 13 mm 650W",
        "Herramientas eléctricas",
        420,
        13,
        "Para madera, metal y mampostería.",
    ),
]


class CorpusArm(FakeArm):
    def __init__(self) -> None:
        super().__init__()
        self.price = {p.id: float(p.precio_bs) for p in CATALOG}

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        self._check()
        if not query:
            return list(CATALOG)
        words = [normalize(w) for w in query.split() if len(w) > 2]
        return [
            p
            for p in CATALOG
            if any(w in normalize(f"{p.nombre} {p.categoria} {p.descripcion}") for w in words)
        ]


class Script:
    """Modelo de guion: acciones del turno y, opcionalmente, la frase que «redacta»."""

    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []
        self.draft = "Claro."

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        deciding = kwargs.get("json_mode") and "decide" in messages[0].content
        content = json.dumps({"acciones": self.actions}) if deciding else self.draft
        return ChatResponse(content=content, model_used="guion", latency_ms=1)


def setup() -> tuple[Script, Any]:
    script, graph, _ = setup_with_arm()
    return script, graph


def setup_with_arm() -> tuple[Script, Any, CorpusArm]:
    script, arm = Script(), CorpusArm()
    graph = build_nova_graph(
        gateway=script,  # type: ignore[arg-type]
        checkpointer=InMemorySaver(),
        arm=arm,  # type: ignore[arg-type]
    )
    return script, graph, arm


async def say(graph: Any, script: Script, n: int, text: str, *actions: dict[str, Any]) -> Any:
    script.actions = list(actions)
    return await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="facts",
        customer_id="u",
        user_input=text,
        resource_id="wa:+59170000011",
        message_id=f"f{n}",
    )


# --- Los cuatro fallos del informe ---------------------------------------------------------


async def test_complemento_pintura_offers_the_roller() -> None:
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "Voy a pintar una pared interior de blanco. ¿Qué tienen?",
        {"accion": "buscar", "producto": "pintura blanca"},
    )
    r = await say(
        graph,
        script,
        2,
        "¿Qué accesorio de su catálogo me serviría para aplicarla?",
        {"accion": "aconsejar", "producto": "accesorio para aplicar pintura"},
    )
    assert "Rodillo" in r["reply_text"], r["reply_text"]
    assert "45.00" in r["reply_text"]
    assert "no vend" not in normalize(r["reply_text"])


async def test_presupuesto_conjunto_adds_and_leaves_the_remainder() -> None:
    script, graph = setup()
    r = await say(
        graph,
        script,
        1,
        "Tengo 250 Bs para pintura blanca y un rodillo. ¿Me alcanza para ambos?",
        {"accion": "buscar", "producto": "pintura blanca"},
        {"accion": "buscar", "producto": "rodillo"},
    )
    text = r["reply_text"]
    assert "230.00" in text and "20.00" in text, text
    assert not (r.get("pending_cart") or {}).get("lineas")
    r2 = await say(graph, script, 2, "¿Cuánto me sobraría?", {"accion": "conversar"})
    assert "20.00" in r2["reply_text"], r2["reply_text"]


async def test_mayoreo_tells_the_real_threshold_without_a_price() -> None:
    script, graph = setup()
    r = await say(
        graph,
        script,
        1,
        "Si compro 10 candados de 50 mm, ¿ya tengo precio mayorista?",
        {"accion": "mayoreo", "producto": "candado 50 mm"},
    )
    text = normalize(r["reply_text"])
    assert "12" in text and "candado" in text, r["reply_text"]
    assert "no tengo ese dato" not in text
    r2 = await say(
        graph,
        script,
        2,
        "¿Y si fueran 12? Solo cotización informativa.",
        {"accion": "mayoreo", "producto": "candado 50 mm", "cantidad": 12},
    )
    text2 = normalize(r2["reply_text"])
    assert "persona" in text2, r2["reply_text"]
    assert not (r2.get("pending_cart") or {}).get("lineas")


async def test_alternativa_herramienta_skips_the_sold_out_one() -> None:
    script, graph = setup()
    r1 = await say(
        graph,
        script,
        1,
        "Necesito perforar concreto para una tarea liviana. ¿Tienen el SDS Plus de 650 W?",
        {"accion": "buscar", "producto": "SDS Plus 650W"},
    )
    assert "agotado" in normalize(r1["reply_text"]), r1["reply_text"]
    r2 = await say(
        graph,
        script,
        2,
        "Mi límite es 500 Bs; ¿hay algo que pueda considerar?",
        {"accion": "aconsejar", "producto": "taladro"},
    )
    text = r2["reply_text"]
    assert "HE-003" in text or "Taladro percutor" in text, text
    assert "980" not in text and "1450" not in text


# --- Lo que hizo qwen3:8b en el informe antes/después (sandbox a3c8da013ec8) -----------------


async def test_mayoreo_without_product_in_the_action_reads_it_from_the_text() -> None:
    """qwen3 leyó «mayoreo» sin nombrar el producto; el cliente sí lo nombró."""
    script, graph = setup()
    r = await say(
        graph,
        script,
        1,
        "Si compro 10 candados de 50 mm, ¿ya tengo precio mayorista?",
        {"accion": "mayoreo"},
    )
    text = normalize(r["reply_text"])
    assert "candado" in text and "12 unidades" in text, r["reply_text"]
    assert "te faltan 2" in text, r["reply_text"]
    assert "de que producto" not in text


async def test_mayoreo_quantity_follow_up_read_as_a_search_keeps_the_threshold() -> None:
    """«¿Y si fueran 12?» tras el umbral: qwen3 lo leyó como búsqueda."""
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "Si compro 10 candados de 50 mm, ¿ya tengo precio mayorista?",
        {"accion": "mayoreo"},
    )
    r = await say(
        graph,
        script,
        2,
        "¿Y si fueran 12? Solo cotización informativa.",
        {"accion": "buscar", "producto": "candado 50 mm"},
    )
    text = normalize(r["reply_text"])
    assert "con 12 ya llegas" in text, r["reply_text"]
    assert "persona" in text
    assert not (r.get("pending_cart") or {}).get("lineas")


async def test_remainder_read_as_cart_view_answers_from_the_saved_plan() -> None:
    """«¿Cuánto me sobraría?»: qwen3 lo leyó como «ver carrito»."""
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "Tengo 250 Bs para pintura blanca y un rodillo. ¿Me alcanza para ambos?",
        {"accion": "buscar", "producto": "pintura blanca"},
        {"accion": "buscar", "producto": "rodillo"},
    )
    r = await say(graph, script, 2, "¿Cuánto me sobraría?", {"accion": "ver_carrito"})
    assert "20.00" in r["reply_text"], r["reply_text"]
    assert "Estábamos viendo" not in r["reply_text"]


async def test_budget_alternative_read_as_a_search_offers_what_fits() -> None:
    """«Mi límite es 500 Bs» tras el agotado: qwen3 buscó otra vez el agotado."""
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "Necesito perforar concreto para una tarea liviana. ¿Tienen el SDS Plus de 650 W?",
        {"accion": "buscar", "producto": "SDS Plus 650W"},
    )
    r = await say(
        graph,
        script,
        2,
        "Mi límite es 500 Bs; ¿hay algo que pueda considerar?",
        {"accion": "buscar", "producto": "SDS Plus 650W"},
    )
    text = r["reply_text"]
    assert "HE-003" in text, text
    assert "980" not in text and "Lo más económico" not in text, text


# --- Pruebas obligatorias de la issue y la adenda ----------------------------------------------


async def _quoted_cart(draft: str) -> str:
    """Carrito cotizado con dos productos de precio y cantidad distintos; el modelo redacta."""
    script, graph = setup()
    script.draft = draft
    r = await say(
        graph,
        script,
        1,
        "Quiero 2 rodillos y 1 candado de 50 mm, paso a recoger",
        {"accion": "agregar", "producto": "rodillo", "cantidad": 2},
        {"accion": "agregar", "producto": "candado 50 mm", "cantidad": 1},
        {"accion": "entrega", "modo": "recojo"},
    )
    return str(r["reply_text"])


async def test_crossed_price_between_products_is_discarded() -> None:
    """Dos productos con precios distintos: Bs 45 es del rodillo, no del candado."""
    text = await _quoted_cart("Perfecto, el candado de acero te sale a Bs 45.00.")
    assert "candado de acero te sale a Bs 45" not in text, text
    assert "Total para recojo en tienda: Bs 165.00" in text


async def test_crossed_quantity_is_discarded() -> None:
    """La cantidad del carrito es del rodillo (2), no del candado (1)."""
    text = await _quoted_cart("Anoté 2 candados de acero.")
    assert "2 candados" not in text, text


async def test_invented_amount_is_discarded() -> None:
    text = await _quoted_cart("Perfecto, el candado de acero te sale a Bs 70.00.")
    assert "70.00" not in text, text


async def test_sold_out_presented_as_available_is_discarded() -> None:
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "¿Tienen el SDS Plus de 650 W?",
        {"accion": "buscar", "producto": "SDS Plus 650W"},
    )
    script.draft = "El Rotomartillo SDS Plus 650W está disponible."
    r = await say(
        graph,
        script,
        2,
        "¿Qué me recomiendan para perforar?",
        {"accion": "aconsejar", "producto": "taladro"},
    )
    assert "está disponible" not in r["reply_text"], r["reply_text"]
    assert "agotado" in normalize(r["reply_text"])


async def test_joint_budget_that_does_not_reach_says_how_much_is_missing() -> None:
    script, graph = setup()
    r = await say(
        graph,
        script,
        1,
        "Tengo 200 Bs para pintura blanca y un rodillo. ¿Me alcanza para ambos?",
        {"accion": "buscar", "producto": "pintura blanca"},
        {"accion": "buscar", "producto": "rodillo"},
    )
    text = r["reply_text"]
    assert "230.00" in text and "faltan Bs 30.00" in text, text


async def test_changing_one_cart_line_keeps_the_other() -> None:
    script, graph = setup()
    await say(
        graph,
        script,
        1,
        "Quiero 2 rodillos y 1 candado de 50 mm",
        {"accion": "agregar", "producto": "rodillo", "cantidad": 2},
        {"accion": "agregar", "producto": "candado 50 mm", "cantidad": 1},
    )
    r = await say(
        graph,
        script,
        2,
        "Mejor que sean 3 rodillos",
        {"accion": "cambiar_cantidad", "numero": 1, "cantidad": 3},
    )
    lines = {ln["id"]: ln["cantidad"] for ln in (r.get("pending_cart") or {}).get("lineas", [])}
    assert lines == {"PI-003": 3, "CE-002": 1}, lines


async def test_conditional_confirmation_creates_no_order(monkeypatch: Any) -> None:
    monkeypatch.setattr(test_commerce_flow, "CATALOGO", CATALOG)
    script, graph, arm = setup_with_arm()
    await say(
        graph,
        script,
        1,
        "Quiero 2 rodillos, paso a recoger",
        {"accion": "agregar", "producto": "rodillo", "cantidad": 2},
        {"accion": "entrega", "modo": "recojo"},
    )
    await say(graph, script, 2, "Sí, pero solo si me hacen descuento", {"accion": "confirmar"})
    await say(graph, script, 3, "No, todavía no lo confirmes", {"accion": "confirmar"})
    assert not arm.orders


async def test_discount_without_policy_promises_nothing() -> None:
    script, graph = setup()
    r = await say(
        graph,
        script,
        1,
        "¿Me hacen un 10% de descuento en el candado?",
        {"accion": "descuento", "producto": "candado"},
    )
    text = normalize(r["reply_text"])
    assert "persona" in text, r["reply_text"]
    assert "%" not in r["reply_text"].replace("10%", "")


async def test_without_backend_there_is_no_commercial_promise() -> None:
    script, graph, arm = setup_with_arm()
    arm.down = True
    script.draft = "El candado de acero cuesta Bs 75.00 y hay stock."
    r = await say(
        graph, script, 1, "¿Cuánto cuesta el candado?", {"accion": "buscar", "producto": "candado"}
    )
    assert "Bs" not in r["reply_text"] and "stock" not in r["reply_text"], r["reply_text"]
    assert not arm.orders


async def test_stale_budget_is_repriced_from_the_arm() -> None:
    """Decisión 2: pasados 10 minutos el saldo se calcula con el precio de hoy."""
    script, graph, arm = setup_with_arm()
    await say(
        graph,
        script,
        1,
        "Tengo 250 Bs para pintura blanca y un rodillo. ¿Me alcanza para ambos?",
        {"accion": "buscar", "producto": "pintura blanca"},
        {"accion": "buscar", "producto": "rodillo"},
    )
    _age_conversation(graph, minutes=11)
    CATALOG[2] = CATALOG[2].model_copy(update={"precio_bs": 50.0})
    try:
        r = await say(graph, script, 2, "¿Cuánto me sobraría?", {"accion": "conversar"})
    finally:
        CATALOG[2] = CATALOG[2].model_copy(update={"precio_bs": 45.0})
    assert "235.00" in r["reply_text"] and "15.00" in r["reply_text"], r["reply_text"]


async def test_stale_budget_without_backend_abstains() -> None:
    script, graph, arm = setup_with_arm()
    await say(
        graph,
        script,
        1,
        "Tengo 250 Bs para pintura blanca y un rodillo. ¿Me alcanza para ambos?",
        {"accion": "buscar", "producto": "pintura blanca"},
        {"accion": "buscar", "producto": "rodillo"},
    )
    _age_conversation(graph, minutes=11)
    arm.down = True
    r = await say(graph, script, 2, "¿Cuánto me sobraría?", {"accion": "conversar"})
    assert "20.00" not in r["reply_text"] and "230.00" not in r["reply_text"], r["reply_text"]


def _age_conversation(graph: Any, *, minutes: int) -> None:
    """Hace que lo leído del ARM en esta conversación tenga `minutes` minutos."""
    config = {"configurable": {"thread_id": make_thread_id("ferreteria", "facts")}}
    snapshot = graph.get_state(config)
    old = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    seen = [{**p, "_fetched_at": old} for p in snapshot.values.get("last_products") or []]
    plan = snapshot.values.get("budget_plan")
    update: dict[str, Any] = {"last_products": seen}
    if plan:
        update["budget_plan"] = {**plan, "leido_en": old}
    graph.update_state(config, update)
