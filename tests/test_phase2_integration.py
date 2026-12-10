"""Pruebas de integración de Fase 2: checkpointer Postgres, bloqueo por cliente y Ollama real."""

import uuid

import pytest

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse, get_model_gateway
from nova.orchestration.graph import open_postgres_graph, run_agent_turn
from nova.orchestration.router import HybridRouter
from nova.orchestration.turn_lock import acquire_conversation_turn_lock


class DeterministicIntegrationGateway:
    """Gateway liviano para probar persistencia de checkpointer en Postgres sin latencia LLM."""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        user_msgs = [m.content for m in messages if m.role == "user"]
        return ChatResponse(
            content=f"Turnos vistos={len(user_msgs)} | Último={user_msgs[-1]}",
            model_used=model or "deterministic-test",
        )

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


@pytest.mark.integration
async def test_conversation_survives_process_restart_with_postgres_checkpointer() -> None:
    """Criterio Fase 2: la conversación sobrevive a reiniciar el proceso (AsyncPostgresSaver)."""
    settings = get_settings()
    conv_id = f"conv_restart_{uuid.uuid4().hex[:10]}"
    tenant_id = settings.nova_default_tenant_id
    gateway = DeterministicIntegrationGateway()

    # Proceso 1: ejecuta turno 1 y cierra completamente el grafo y conexión
    async with open_postgres_graph(gateway=gateway, settings=settings) as graph_1:
        res_1 = await run_agent_turn(
            graph_1,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            customer_id="cust_1",
            user_input="Hola, ¿cuál es el horario?",
        )
        assert res_1["turn_count"] == 1
        assert res_1["route"] == "atencion"
        assert "Turnos vistos=1" in res_1["reply_text"]

    # Proceso 2 (nuevo grafo compilado, nueva conexión): debe recordar turno 1 desde Postgres
    async with open_postgres_graph(gateway=gateway, settings=settings) as graph_2:
        res_2 = await run_agent_turn(
            graph_2,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            customer_id="cust_1",
            user_input="Quiero comprar 2 unidades",
        )
        assert res_2["turn_count"] == 2
        assert res_2["route"] == "ventas"
        assert "Turnos vistos=2" in res_2["reply_text"]
        assert len(res_2["messages"]) == 4


@pytest.mark.integration
async def test_per_conversation_turn_lock_prevents_concurrent_turns() -> None:
    """Verifica que el advisory lock en Postgres garantice un turno a la vez por cliente."""
    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    conv_id = f"conv_lock_{uuid.uuid4().hex[:8]}"

    async with (
        get_db_connection(settings, register_pgvector=False) as conn_1,
        get_db_connection(settings, register_pgvector=False) as conn_2,
    ):
        acquired_1 = await acquire_conversation_turn_lock(
            conn_1,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=True,
        )
        assert acquired_1 is True

        # Mientras conn_1 sostiene el turno, conn_2 no puede adquirir el bloqueo
        acquired_2 = await acquire_conversation_turn_lock(
            conn_2,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=False,
        )
        assert acquired_2 is False

        # Al cerrar la transacción de conn_1, el bloqueo se libera y conn_2 puede avanzar
        await conn_1.commit()

        acquired_2_after = await acquire_conversation_turn_lock(
            conn_2,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=False,
        )
        assert acquired_2_after is True
        await conn_2.commit()


@pytest.mark.integration
async def test_hybrid_router_real_ollama_fallback_on_ambiguous_phrase() -> None:
    """Verifica la etapa LLM del router híbrido contra Ollama local (llama3.2:latest)."""
    settings = get_settings()
    gateway = get_model_gateway(settings)
    router = HybridRouter(gateway=gateway, settings=settings)

    # Frase ambigua sin palabras clave de regla -> debe invocar a llama3.2 en JSON
    decision = await router.route("Me gustaría saber si manejan tallas grandes para regalo")
    assert decision.source == "llm"
    assert decision.route in ("atencion", "ventas")
