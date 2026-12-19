"""Capa 4: Grafo LangGraph con checkpointer en PostgreSQL y especialistas controlados."""

import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from typing import Any, cast

import psycopg
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nova.arm.client import OrderSystem
from nova.config import Settings, get_settings
from nova.context.rag import SelfCorrectiveRagService
from nova.execution.receipt_extractor import (
    OllamaVisionReceiptExtractor,
    ReceiptExtractor,
    ResponsesVisionReceiptExtractor,
)
from nova.infra.models_gateway import (
    ModelGateway,
    get_model_gateway,
)
from nova.infra.storage import StorageBackend, get_storage_backend
from nova.orchestration.intents import INTENT_SPECIALIST, SPECIALISTS, owned_intent
from nova.orchestration.nodes.specialists import SpecialistNodes
from nova.orchestration.nodes.supervisor import SupervisorNodes
from nova.orchestration.nodes.turn import TurnNodes
from nova.orchestration.nodes.writer import WriterNodes
from nova.orchestration.router import HybridRouter
from nova.orchestration.state import (
    STATE_SCHEMA_VERSION,
    NovaState,
)
from nova.orchestration.subgraphs import build_specialist_graph
from nova.security.human_destination import HumanHandoffDestination

__all__ = [
    "INTENT_SPECIALIST",
    "build_nova_graph",
    "make_thread_id",
    "open_postgres_graph",
    "owned_intent",
    "run_agent_turn",
]


def make_thread_id(tenant_id: str, conversation_id: int | str) -> str:
    """Construye un thread_id aislado por inquilino y conversación."""
    return f"{tenant_id}:{conversation_id}"


def build_nova_graph(
    *,
    gateway: ModelGateway,
    settings: Settings | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    rag_service: SelfCorrectiveRagService | None = None,
    arm: OrderSystem | None = None,
    storage: StorageBackend | None = None,
    receipt_extractor: ReceiptExtractor | None = None,
    human: HumanHandoffDestination | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Construye y compila el grafo LangGraph de Nova (Fases 2-3).

    Con `arm`, un nodo de comercio por código atiende comprobantes, datos del negocio,
    catálogo, carrito, pedido y estado antes del modelo.
    """
    cfg = settings or get_settings()
    if not cfg.arm_enabled:
        arm = None
    router = HybridRouter(gateway=gateway, settings=cfg)
    media_storage = storage or (get_storage_backend(cfg) if arm is not None else None)
    extractor = receipt_extractor
    if extractor is None and arm is not None:
        extractor = (
            ResponsesVisionReceiptExtractor(cfg)
            if cfg.model_provider == "responses"
            else OllamaVisionReceiptExtractor(cfg)
        )

    class Nodes(TurnNodes, SupervisorNodes, SpecialistNodes, WriterNodes):
        pass

    nodes = Nodes(
        gateway=gateway,
        cfg=cfg,
        router=router,
        arm=arm,
        rag_service=rag_service,
        media_storage=media_storage,
        extractor=extractor,
        human=human,
    )

    builder: StateGraph[NovaState] = StateGraph(NovaState)
    builder.add_node("degradation_gate", nodes.degradation_gate)
    builder.add_node("router", nodes.router_node)
    for name in SPECIALISTS:
        builder.add_node(f"specialist_{name}", build_specialist_graph(nodes, name))
    builder.add_node("writer", nodes.writer_node)
    builder.add_node("finalize", nodes.finalize_node)

    builder.add_edge(START, "degradation_gate")
    builder.add_conditional_edges(
        "degradation_gate",
        nodes.route_after_gate,
        {"router": "router", "finalize": "finalize"},
    )
    specialist_nodes: dict[Hashable, str] = {
        f"specialist_{name}": f"specialist_{name}" for name in SPECIALISTS
    }
    builder.add_conditional_edges("router", nodes.select_specialist_node, specialist_nodes)
    # Un mensaje con varias preguntas pasa por varios especialistas antes de redactar.
    for name in SPECIALISTS:
        builder.add_conditional_edges(
            f"specialist_{name}",
            nodes.after_specialist,
            {**specialist_nodes, "writer": "writer", "finalize": "finalize"},
        )
    builder.add_edge("writer", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


_checkpoint_schema_ready: set[str] = set()
_checkpoint_schema_lock = asyncio.Lock()


async def ensure_checkpoint_schema(cfg: Settings, *, require_stage_fence: bool = True) -> None:
    """Crea las tablas del checkpointer e instala los triggers de staging una vez por proceso.

    Varios turnos a la vez (o varias instancias) no deben chocar al crearlas: dentro del
    proceso se serializa, y si otra instancia ganó la carrera se vuelve a intentar.
    """
    if cfg.database_url in _checkpoint_schema_ready:
        return
    async with _checkpoint_schema_lock:
        if cfg.database_url in _checkpoint_schema_ready:
            return
        for attempt in range(3):
            try:
                async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as checkpointer:
                    await checkpointer.setup()
                break
            except psycopg.errors.UniqueViolation:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.2)
        if require_stage_fence:
            from nova.infra.db import get_db_connection
            from nova.orchestration.checkpoint_stage import install_stage_write_fence

            async with get_db_connection(cfg, register_pgvector=False) as conn:
                await install_stage_write_fence(conn)
                await conn.commit()
        _checkpoint_schema_ready.add(cfg.database_url)


@asynccontextmanager
async def open_postgres_graph(
    *,
    gateway: ModelGateway | None = None,
    settings: Settings | None = None,
    enable_rag: bool = False,
    arm: OrderSystem | None = None,
    storage: StorageBackend | None = None,
    receipt_extractor: ReceiptExtractor | None = None,
    conn: Any | None = None,
) -> AsyncIterator[CompiledStateGraph[Any, Any, Any, Any]]:
    """Abre el checkpointer persistente en PostgreSQL y devuelve el grafo compilado.

    Con `conn` (Agente #9) el checkpoint se escribe en ESA transacción: si el turno se deshace,
    el estado del grafo también, y el reintento parte del mismo estado que el intento fallido.
    """
    cfg = settings or get_settings()
    model_gw = gateway or get_model_gateway(cfg)
    rag_svc = (
        SelfCorrectiveRagService(gateway=model_gw, settings=cfg)
        if enable_rag and cfg.semantic_memory_enabled
        else None
    )
    if conn is not None:
        await ensure_checkpoint_schema(cfg)
        yield build_nova_graph(
            gateway=model_gw,
            settings=cfg,
            checkpointer=AsyncPostgresSaver(conn),
            rag_service=rag_svc,
            arm=arm,
            storage=storage,
            receipt_extractor=receipt_extractor,
        )
        return
    await ensure_checkpoint_schema(cfg)
    async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as checkpointer:
        yield build_nova_graph(
            gateway=model_gw,
            settings=cfg,
            checkpointer=checkpointer,
            rag_service=rag_svc,
            arm=arm,
            storage=storage,
            receipt_extractor=receipt_extractor,
        )


async def run_agent_turn(
    graph: CompiledStateGraph[Any, Any, Any, Any],
    *,
    tenant_id: str,
    conversation_id: int | str,
    customer_id: int | str,
    user_input: str,
    button_reply_id: str | None = None,
    has_image: bool = False,
    media_storage_key: str | None = None,
    degradation_mode: str | None = None,
    resource_id: str | None = None,
    message_id: str | None = None,
    customer_context: str = "",
    transcript: list[dict[str, str]] | None = None,
    related_past: list[str] | None = None,
    topic_state: dict[str, Any] | None = None,
    topic_notice: dict[str, Any] | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Ejecuta un turno del agente asociado a un thread_id persistente (o de staging)."""
    resolved_thread_id = thread_id or make_thread_id(tenant_id, conversation_id)
    turn_input: NovaState = {
        "schema_version": STATE_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "conversation_id": str(conversation_id),
        "customer_id": str(customer_id),
        "user_input": user_input,
        "button_reply_id": button_reply_id,
        "has_image": has_image,
        "media_storage_key": media_storage_key,
        # Cada turno parte sin evidencia de cifras ni QR del turno anterior.
        "commerce_action": "",
        "authorized_amounts_bs": [],
        "authorized_order_codes": [],
        "preserve_pii_tokens": [],
        "outbound_image": None,
        "plan": [],
        "facts": None,
        "specialists_used": [],
        "customer_context": customer_context,
        "transcript": transcript or [],
        "related_past": related_past or [],
        "memory_note": {},
        "arm_calls": [],
        "code_only": False,
        "topic_notice": topic_notice,
    }
    if topic_state is not None:
        # La memoria del tema manda sobre lo que el grafo recuerde por su cuenta.
        turn_input.update(cast(NovaState, topic_state))
    if resource_id:
        turn_input["resource_id"] = resource_id
    if message_id:
        turn_input["message_id"] = message_id
    if degradation_mode is not None:
        turn_input["degradation_mode"] = degradation_mode

    result = await graph.ainvoke(
        turn_input,
        config={"configurable": {"thread_id": resolved_thread_id}},
    )
    return dict(result)
