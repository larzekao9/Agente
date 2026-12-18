"""Pruebas unitarias de Fase 2: gateway fallback, prompts, router 50 frases y degradación."""

import json
from typing import Any

import httpx

from nova.config import Settings
from nova.context.prompts import (
    PROMPT_VERSION,
    SPECIALIST_REGISTRY,
    build_system_prompt,
    get_prompt_fingerprint,
)
from nova.infra.models_gateway import (
    ChatMessage,
    ChatResponse,
    ModelUnavailableError,
    OllamaGateway,
)
from nova.ops.degradation import DegradationMode
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.orchestration.router import HybridRouter
from tests.fake_human import FakeHumanDestination

# 50 frases etiquetadas en español para verificar el criterio de Fase 2 (>= 90 % de acierto)
ROUTER_50_PHRASES: list[tuple[str, str]] = [
    # 10 atencion
    ("Hola, buenos días", "atencion"),
    ("¿Cuál es su horario de atención?", "atencion"),
    ("¿Dónde queda la tienda física?", "atencion"),
    ("¿Qué productos tienen en el catálogo?", "atencion"),
    ("¿Tienen stock de la mochila negra?", "atencion"),
    ("¿Cuál es el precio de los audífonos?", "atencion"),
    ("¿Cuál es la política de cambios?", "atencion"),
    ("Buenas tardes", "atencion"),
    ("¿A qué hora cierran hoy?", "atencion"),
    ("¿Cuál es la mejor empresa de envíos?", "atencion"),
    # 10 ventas
    ("Quiero comprar 2 polos talla M", "ventas"),
    ("Quisiera hacer un pedido para mañana", "ventas"),
    ("¿Cuánto cuesta el envío a Miraflores?", "ventas"),
    ("¿Hacen delivery a San Isidro?", "ventas"),
    ("Prefiero recojo en tienda, quiero pedir uno", "ventas"),
    ("Me llevo la cafetera gris", "ventas"),
    ("Necesito cotizar 5 unidades", "ventas"),
    ("Quiero modificar mi pedido actual", "ventas"),
    ("Quiero cambiar la dirección de entrega", "ventas"),
    ("Quiero armar un pedido con 3 productos", "ventas"),
    # 10 pagos
    ("Ya pagué, te envío el comprobante", "pagos"),
    ("¿Cuáles son los datos de pago?", "pagos"),
    ("¿Aceptan Yape o Plin?", "pagos"),
    ("Acabo de hacer la transferencia bancaria", "pagos"),
    ("Te adjunto el voucher de mi depósito", "pagos"),
    ("¿A qué número de cuenta debo depositar?", "pagos"),
    ("Aquí está la captura de pago", "pagos"),
    ("¿Cómo puedo pagar mi pedido?", "pagos"),
    ("Ya hice el pago, el número de operación es 88412", "pagos"),
    ("¿Qué métodos de pago aceptan?", "pagos"),
    # 10 postventa
    ("¿Dónde está mi pedido?", "postventa"),
    ("Quiero solicitar un reembolso", "postventa"),
    ("Mi producto llegó roto", "postventa"),
    ("Quiero hacer un reclamo por mi compra", "postventa"),
    ("El paquete nunca llegó", "postventa"),
    ("Necesito una devolución porque vino equivocado", "postventa"),
    ("¿Cuál es el estado de mi pedido PED-104?", "postventa"),
    ("Quiero cancelar mi pedido", "postventa"),
    ("El artículo vino defectuoso y quiero garantía", "postventa"),
    ("¿Cómo hago el seguimiento de mi envío?", "postventa"),
    # 10 handoff
    ("Quiero hablar con una persona", "handoff"),
    ("Pásame con un asesor por favor", "handoff"),
    ("Prefiero atención humana", "handoff"),
    ("Voy a poner una denuncia en Indecopi", "handoff"),
    ("Esto es una estafa, quiero a mi abogado", "handoff"),
    ("Necesito hablar con un operador ya", "handoff"),
    ("Los voy a demandar por fraude", "handoff"),
    ("Conéctame con alguien del equipo", "handoff"),
    ("Quiero un humano, no un bot", "handoff"),
    ("Me están haciendo un robo, voy a denunciar", "handoff"),
]


class StubGateway:
    """Gateway determinista en memoria para pruebas unitarias del grafo."""

    def __init__(self, *, fail_all: bool = False) -> None:
        self.fail_all = fail_all
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        self.calls.append({"model": model, "messages": messages, "json_mode": json_mode})
        if self.fail_all:
            raise ModelUnavailableError("Simulated total outage")
        if json_mode:
            return ChatResponse(
                content=json.dumps({"route": "atencion", "reason": "stub_llm"}),
                model_used=model or "stub-router",
            )
        return ChatResponse(
            content=f"Respuesta Nova ({model or 'stub'}): recibido.",
            model_used=model or "stub-chat",
        )

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return not self.fail_all


async def test_router_accuracy_on_50_phrases() -> None:
    """Criterio Fase 2: el router híbrido acierta >= 90 % en 50 frases."""
    assert len(ROUTER_50_PHRASES) == 50
    router = HybridRouter(gateway=StubGateway())

    correct = 0
    misses: list[tuple[str, str, str]] = []
    for phrase, expected in ROUTER_50_PHRASES:
        decision = await router.route(phrase)
        if decision.route == expected:
            correct += 1
        else:
            misses.append((phrase, expected, decision.route))

    accuracy = correct / len(ROUTER_50_PHRASES)
    assert accuracy >= 0.90, f"Accuracy {accuracy:.2%} < 90%. Fallos: {misses}"


async def test_router_button_and_image_rules() -> None:
    router = HybridRouter(gateway=StubGateway())

    btn_human = await router.route("clic", button_reply_id="btn_human")
    assert btn_human.route == "handoff"
    assert btn_human.source == "rule"

    img_receipt = await router.route("", has_image=True)
    assert img_receipt.route == "pagos"
    assert img_receipt.source == "rule"


def test_versioned_prompts_and_registry() -> None:
    assert PROMPT_VERSION == "2.0.0"
    assert set(SPECIALIST_REGISTRY.keys()) == {
        "atencion",
        "ventas",
        "pagos",
        "postventa",
        "handoff",
    }
    prompt = build_system_prompt("pagos")
    assert "nunca confirmes un pago" in prompt.lower()
    fp = get_prompt_fingerprint("pagos")
    assert fp.startswith(f"{PROMPT_VERSION}:pagos:")


async def test_ollama_gateway_fallback_and_mandatory_options() -> None:
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if body["model"] == "qwen3:8b":
            return httpx.Response(503, json={"error": "model overloaded"})
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "Hola desde respaldo"},
                "prompt_eval_count": 12,
                "eval_count": 5,
            },
        )

    settings = Settings(
        ollama_chat_model="qwen3:8b",
        ollama_fallback_model="llama3.2:latest",
        ollama_num_ctx=8192,
        ollama_keep_alive="15m",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gw = OllamaGateway(settings, client=client)
        resp = await gw.chat([ChatMessage(role="user", content="Hola")])

    assert resp.content == "Hola desde respaldo"
    assert resp.model_used == "llama3.2:latest"
    assert resp.used_fallback is True
    assert len(seen_payloads) == 2
    # Verificar ajustes obligatorios de Ollama (§8)
    assert seen_payloads[0]["options"]["num_ctx"] == 8192
    assert seen_payloads[0]["keep_alive"] == "15m"


async def test_graph_degradation_modes_and_model_outage() -> None:
    stub = StubGateway()
    graph = build_nova_graph(gateway=stub, human=FakeHumanDestination())

    # 1. Modo OFF: no llama al modelo
    res_off = await run_agent_turn(
        graph,
        tenant_id="default",
        conversation_id="c_off",
        customer_id="u_1",
        user_input="Hola",
        degradation_mode=DegradationMode.OFF.value,
    )
    assert res_off["model_used"] == "degraded:off"
    assert len(stub.calls) == 0

    # 2. Modo HUMAN_ONLY: marca handoff sin llamar al modelo
    res_human = await run_agent_turn(
        graph,
        tenant_id="default",
        conversation_id="c_human",
        customer_id="u_1",
        user_input="Quiero comprar",
        degradation_mode=DegradationMode.HUMAN_ONLY.value,
    )
    assert res_human["handoff_requested"] is True
    assert len(stub.calls) == 0

    # 3. Modo READ_ONLY: bloquea ventas y deriva a humano
    res_ro = await run_agent_turn(
        graph,
        tenant_id="default",
        conversation_id="c_ro",
        customer_id="u_1",
        resource_id="wa:+59170000097",
        user_input="Quiero comprar 2 polos",
        degradation_mode=DegradationMode.READ_ONLY.value,
    )
    assert res_ro["model_used"] == "degraded:read_only"
    assert res_ro["handoff_requested"] is True

    # 4. Caída total de modelos -> degrada limpiamente a NO_LLM
    outage_graph = build_nova_graph(gateway=StubGateway(fail_all=True))
    res_outage = await run_agent_turn(
        outage_graph,
        tenant_id="default",
        conversation_id="c_outage",
        customer_id="u_1",
        user_input="¿Cuál es el horario?",
    )
    assert res_outage["model_used"] == "degraded:no_llm"
    assert "opciones rápidas" in res_outage["reply_text"]
