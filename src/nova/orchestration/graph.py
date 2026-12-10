"""Capa 4: Grafo LangGraph con checkpointer en PostgreSQL y especialistas controlados."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nova.config import Settings, get_settings
from nova.context.prompts import (
    SpecialistName,
    build_system_prompt,
    get_prompt_fingerprint,
)
from nova.context.rag import SelfCorrectiveRagService
from nova.execution.output_verifier import verify_output_text
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import (
    ChatMessage,
    ModelGateway,
    ModelUnavailableError,
    get_model_gateway,
)
from nova.ops.degradation import (
    DegradationMode,
    build_degraded_reply,
    parse_degradation_mode,
)
from nova.orchestration.router import HybridRouter
from nova.orchestration.state import (
    STATE_SCHEMA_VERSION,
    ConversationTurnMessage,
    NovaState,
)
from nova.security.guardrails import evaluate_input_guardrails
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)

MAX_HISTORY_MESSAGES = 12


def make_thread_id(tenant_id: str, conversation_id: int | str) -> str:
    """Construye un thread_id aislado por inquilino y conversación."""
    return f"{tenant_id}:{conversation_id}"


def build_nova_graph(
    *,
    gateway: ModelGateway,
    settings: Settings | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    rag_service: SelfCorrectiveRagService | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Construye y compila el grafo LangGraph de Nova (Fases 2-3)."""
    cfg = settings or get_settings()
    router = HybridRouter(gateway=gateway, settings=cfg)

    async def degradation_gate(state: NovaState) -> NovaState:
        mode = parse_degradation_mode(state.get("degradation_mode") or cfg.nova_degradation_mode)
        degraded = build_degraded_reply(mode)
        if degraded is not None:
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "degradation_mode": mode.value,
                "route": "handoff" if degraded.handoff_requested else "atencion",
                "route_source": "degradation",
                "route_reason": f"mode:{mode.value}",
                "model_tier": "small",
                "model_used": f"degraded:{mode.value}",
                "used_fallback": True,
                "handoff_requested": degraded.handoff_requested,
                "reply_text": degraded.text,
            }
        # Capa 2: Guardrail de entrada (inyección de prompt, exfiltración, descuentos falsos)
        guard = evaluate_input_guardrails(state.get("user_input", ""))
        if guard.blocked and guard.safe_rejection_reply:
            logger.warning(
                "input_guardrail_blocked",
                flags=guard.flags,
                masked_input=guard.masked_for_log[:200],
            )
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "degradation_mode": mode.value,
                "route": "atencion",
                "route_source": "input_guardrail",
                "route_reason": ",".join(guard.flags),
                "model_tier": "small",
                "model_used": "guardrail:blocked",
                "used_fallback": False,
                "handoff_requested": False,
                "reply_text": guard.safe_rejection_reply,
            }

        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "degradation_mode": mode.value,
        }

    def route_after_gate(state: NovaState) -> str:
        mode = parse_degradation_mode(state.get("degradation_mode"))
        if mode in (DegradationMode.OFF, DegradationMode.HUMAN_ONLY, DegradationMode.NO_LLM):
            return "finalize"
        if state.get("route_source") == "input_guardrail":
            return "finalize"
        return "router"

    async def router_node(state: NovaState) -> NovaState:
        decision = await router.route(
            state.get("user_input", ""),
            button_reply_id=state.get("button_reply_id"),
            has_image=bool(state.get("has_image", False)),
        )
        return {
            "route": decision.route,
            "route_source": decision.source,
            "route_reason": decision.reason,
            "model_tier": decision.model_tier,
        }

    def select_specialist_node(state: NovaState) -> str:
        route = state.get("route", "atencion")
        return f"specialist_{route}"

    def _make_specialist_node(specialist: SpecialistName) -> Any:
        async def _node(state: NovaState) -> NovaState:
            fingerprint = get_prompt_fingerprint(specialist)
            mode = parse_degradation_mode(state.get("degradation_mode"))

            # Escalamiento directo a humano sin gastar tokens del LLM
            if specialist == "handoff":
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "deterministic:handoff",
                    "used_fallback": False,
                    "handoff_requested": True,
                    "reply_text": (
                        "Entendido, te conecto de inmediato con una persona de nuestro equipo. "
                        "A partir de aquí ella continuará tu atención."
                    ),
                }

            # Modo READ_ONLY: bloquear flujos de escritura (ventas, pagos, postventa)
            if mode == DegradationMode.READ_ONLY and specialist in ("ventas", "pagos", "postventa"):
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "degraded:read_only",
                    "used_fallback": True,
                    "handoff_requested": True,
                    "reply_text": (
                        "En este momento solo puedo responder consultas informativas. "
                        "Te conecto con una persona de nuestro equipo para continuar con tu "
                        "solicitud."
                    ),
                }

            # Especialista de atención con RAG autocrítico si está habilitado (Fase 3)
            if specialist == "atencion" and rag_service is not None:
                user_query = state.get("user_input", "").strip()
                tenant_id = state.get("tenant_id") or cfg.nova_default_tenant_id
                async with get_db_connection(cfg, register_pgvector=True) as rag_conn:
                    rag_res = await rag_service.answer(
                        rag_conn,
                        tenant_id=tenant_id,
                        query=user_query,
                        scope="politica",
                    )
                    await rag_conn.commit()
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": (
                        "rag:cache"
                        if rag_res.from_cache
                        else "rag:abstained"
                        if rag_res.abstained
                        else f"rag:{cfg.ollama_chat_model}"
                    ),
                    "used_fallback": rag_res.abstained,
                    "handoff_requested": False,
                    "reply_text": rag_res.answer,
                }

            system_prompt = build_system_prompt(specialist)
            history = list(state.get("messages") or [])[-MAX_HISTORY_MESSAGES:]
            chat_messages: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
            for item in history:
                chat_messages.append(ChatMessage(role=item["role"], content=item["content"]))
            chat_messages.append(
                ChatMessage(role="user", content=state.get("user_input", "") or "(mensaje vacío)")
            )

            # RF-08: modelo pequeño para consultas simples, modelo principal para flujos complejos
            chosen_model = (
                cfg.ollama_router_model
                if state.get("model_tier") == "small"
                else cfg.ollama_chat_model
            )

            try:
                resp = await gateway.chat(
                    chat_messages,
                    model=chosen_model,
                    temperature=0.2,
                    allow_fallback=True,
                )
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": resp.model_used,
                    "used_fallback": resp.used_fallback,
                    "handoff_requested": False,
                    "reply_text": resp.content,
                }
            except ModelUnavailableError as exc:
                logger.error(
                    "specialist_degraded_to_no_llm",
                    specialist=specialist,
                    error=str(exc),
                )
                fallback = build_degraded_reply(DegradationMode.NO_LLM)
                assert fallback is not None
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "degraded:no_llm",
                    "used_fallback": True,
                    "handoff_requested": False,
                    "reply_text": fallback.text,
                }

        return _node

    async def finalize_node(state: NovaState) -> NovaState:
        next_turn = int(state.get("turn_count") or 0) + 1
        user_text = state.get("user_input", "")
        reply_text = state.get("reply_text", "")

        # Capa 5/6: Verificación de frases prohibidas y enmascarado de PII antes de salir
        out_check = verify_output_text(reply_text)
        if not out_check.ok:
            logger.warning("output_guardrail_rejected", violations=out_check.violations)
            reply_text = (
                "No puedo confirmar esa información automáticamente. "
                "¿Deseas que te conecte con una persona de nuestro equipo para ayudarte?"
            )
        safe_reply = mask_pii(reply_text)

        new_messages: list[ConversationTurnMessage] = [
            {"role": "user", "content": mask_pii(user_text)},
            {"role": "assistant", "content": safe_reply},
        ]
        return {
            "turn_count": next_turn,
            "reply_text": safe_reply,
            "messages": new_messages,
        }

    builder: StateGraph[NovaState] = StateGraph(NovaState)
    builder.add_node("degradation_gate", degradation_gate)
    builder.add_node("router", router_node)
    builder.add_node("specialist_atencion", _make_specialist_node("atencion"))
    builder.add_node("specialist_ventas", _make_specialist_node("ventas"))
    builder.add_node("specialist_pagos", _make_specialist_node("pagos"))
    builder.add_node("specialist_postventa", _make_specialist_node("postventa"))
    builder.add_node("specialist_handoff", _make_specialist_node("handoff"))
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "degradation_gate")
    builder.add_conditional_edges(
        "degradation_gate",
        route_after_gate,
        {"router": "router", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "router",
        select_specialist_node,
        {
            "specialist_atencion": "specialist_atencion",
            "specialist_ventas": "specialist_ventas",
            "specialist_pagos": "specialist_pagos",
            "specialist_postventa": "specialist_postventa",
            "specialist_handoff": "specialist_handoff",
        },
    )
    for specialist_node in (
        "specialist_atencion",
        "specialist_ventas",
        "specialist_pagos",
        "specialist_postventa",
        "specialist_handoff",
    ):
        builder.add_edge(specialist_node, "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


@asynccontextmanager
async def open_postgres_graph(
    *,
    gateway: ModelGateway | None = None,
    settings: Settings | None = None,
    enable_rag: bool = False,
) -> AsyncIterator[CompiledStateGraph[Any, Any, Any, Any]]:
    """Abre el checkpointer persistente en PostgreSQL y devuelve el grafo compilado."""
    cfg = settings or get_settings()
    model_gw = gateway or get_model_gateway(cfg)
    rag_svc = SelfCorrectiveRagService(gateway=model_gw, settings=cfg) if enable_rag else None
    async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as checkpointer:
        await checkpointer.setup()
        yield build_nova_graph(
            gateway=model_gw,
            settings=cfg,
            checkpointer=checkpointer,
            rag_service=rag_svc,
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
    degradation_mode: str | None = None,
) -> dict[str, Any]:
    """Ejecuta un turno del agente asociado a un thread_id persistente."""
    thread_id = make_thread_id(tenant_id, conversation_id)
    turn_input: NovaState = {
        "schema_version": STATE_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "conversation_id": str(conversation_id),
        "customer_id": str(customer_id),
        "user_input": user_input,
        "button_reply_id": button_reply_id,
        "has_image": has_image,
    }
    if degradation_mode is not None:
        turn_input["degradation_mode"] = degradation_mode

    result = await graph.ainvoke(
        turn_input,
        config={"configurable": {"thread_id": thread_id}},
    )
    return dict(result)
