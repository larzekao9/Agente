"""Pruebas de Tarea 1: saludos por código, políticas desde ARM y respuesta fija sin modelo."""

from __future__ import annotations

from typing import Any

from nova.arm.schemas import Hallazgo
from nova.execution.attention_flow import FALLBACK_UNRECOGNIZED_REPLY, handle_greeting
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class SpyGateway:
    """Falla o cuenta llamadas si algún especialista intenta usar el modelo libre con ARM."""

    def __init__(self) -> None:
        self.chat_calls = 0

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        self.chat_calls += 1
        return ChatResponse(content='{"route": "atencion"}', model_used=model or "spy")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class FakeArmPolicies:
    """Stub mínimo de OrderSystem para verificar saludos, políticas y fallback fijo."""

    def __init__(self, hallazgos: list[Hallazgo] | None = None) -> None:
        self._hallazgos = hallazgos or []
        self.policy_queries: list[str] = []

    async def search_policies(
        self, *, tenant_id: str, query: str, k: int = 3
    ) -> list[Hallazgo]:
        self.policy_queries.append(query)
        return self._hallazgos

    async def get_customer_order(self, **kwargs: Any) -> list[Any]:
        return []

    async def search_catalog(self, **kwargs: Any) -> list[Any]:
        return []


def test_greeting_preserves_pending_cart_and_action() -> None:
    cart = {"lineas": [{"id": "p1", "nombre": "Taladro", "cantidad": 1, "precio_bs": 100.0}]}
    action = {"tipo": "cancelar", "codigo": "P-001"}

    out = handle_greeting("hola, buenos días!", pending_cart=cart, pending_action=action)
    assert out.handled is True
    assert out.action == "greeting"
    assert "¡Hola!" in out.reply_text
    assert out.pending_cart == cart
    assert out.pending_action == action

    # Un saludo mezclado con compra NO se captura como saludo puro
    mixed = handle_greeting("hola, quiero un taladro")
    assert mixed.handled is False


async def test_task1_hola_policy_and_unrecognized_with_arm() -> None:
    spy = SpyGateway()
    arm = FakeArmPolicies(
        hallazgos=[
            Hallazgo(
                id=1,
                fuenteId=1,
                titulo="Política de cambios",
                texto="Los cambios se aceptan dentro de los 7 días con boleta.",
                puntaje=0.95,
            )
        ]
    )
    graph = build_nova_graph(gateway=spy, arm=arm)  # type: ignore[arg-type]

    # 1. "hola" saluda sin llamar al LLM
    res_hola = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="c1",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="hola",
    )
    assert "¡Hola!" in res_hola["reply_text"]
    assert res_hola["model_used"] in {"code:commerce", "code:fallback"}

    # 2. Pregunta de cambios devuelve la política publicada en el ARM
    res_pol = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="c2",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="¿Cuál es su política de cambios?",
    )
    assert "7 días con boleta" in res_pol["reply_text"]
    assert len(arm.policy_queries) == 1

    # 3. "cerrado" o texto sin sentido -> respuesta fija, nunca modelo libre
    spy_before = spy.chat_calls
    res_closed = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="c3",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="cerrado",
    )
    assert res_closed["reply_text"] == FALLBACK_UNRECOGNIZED_REPLY
    assert res_closed["model_used"] == "code:fallback"
