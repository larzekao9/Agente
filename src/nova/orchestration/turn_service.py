"""Servicio común de ejecución de turnos (webhook real de Kapso y simulador).

Unifica en un solo lugar el ciclo completo:
  inbox (con lock por conversación y descarga de adjuntos)
  -> LangGraph (con ARM cuando ARM_API_KEY está configurada)
  -> traza auditable (record_turn_trace)
  -> pase a persona (escalate_conversation_to_human)
  -> outbox_messages (texto o imagen)
  -> envío por ChannelAdapter (KapsoAdapter si hay KAPSO_API_KEY).
"""

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
import structlog

from nova.arm.cache import CachedArmOrderSystem
from nova.arm.client import ArmOrderSystem, OrderSystem
from nova.arm.human import ArmHumanDestination
from nova.arm.operation_context import ArmWriteContext, bind_arm_write_context
from nova.channel.dispatcher import dispatch_outbox_batch, process_conversation_inbox
from nova.channel.inbound import build_turn
from nova.channel.inbox_state import (
    Attempt,
    mark_failed,
    ready_conversations,
    record_failure,
    register_attempt,
)
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.models import ChannelAdapter
from nova.channel.tenants import arm_key_for_tenant, settings_for_tenant
from nova.channel.transcribe import transcribe_audio
from nova.config import Settings, get_settings
from nova.context.memory import LongTermMemoryService, format_memories_for_prompt
from nova.context.transcript import load_transcript
from nova.context.vectors import index_conversation, search_conversation
from nova.execution.brain import has_customer_confirmation
from nova.execution.choices import (
    PICK_ID,
    expand_numbers,
    interactive_payload,
    only_picks,
    tapped,
)
from nova.execution.commerce_flow import build_resource_id, normalize
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ModelGateway, get_model_gateway
from nova.infra.storage import get_storage_backend
from nova.memory.long_term import confirms_erase
from nova.memory.store import record_rate_limit
from nova.memory.turn import load_memory, store_memory
from nova.operations.authorization import ActionSource
from nova.ops.observability import TurnTraceInput, get_emergency_mode, record_turn_trace
from nova.ops.token_meter import TokenMeter
from nova.ops.turn_stats import step, track_turn
from nova.orchestration.graph import make_thread_id, open_postgres_graph, run_agent_turn
from nova.orchestration.turn_fence import owns_live_claim
from nova.security.handoff import (
    escalate_conversation_to_human,
    is_conversation_in_handoff,
    set_handoff_delivery,
)
from nova.security.human_destination import notify_human
from nova.security.rate_limit import check_message_limit

logger = structlog.get_logger(__name__)

StepCallback = Callable[[str, dict[str, Any]], None]


def build_default_arm(settings: Settings, tenant_id: str) -> ArmOrderSystem | None:
    """Construye el cliente del ARM con la clave del negocio, si está configurada."""
    key = arm_key_for_tenant(settings, tenant_id)
    if not key:
        return None
    return CachedArmOrderSystem(settings=settings, api_key=key, protected_writes=True)


async def _related_past(
    settings: Settings,
    gateway: ModelGateway,
    *,
    tenant_id: str,
    conversation_db_id: int,
    customer_id: int,
    text: str,
    transcript: list[dict[str, str]],
    batch_ids: list[int],
) -> list[str]:
    """Guarda los fragmentos pendientes y trae los que hablan de lo mismo que ahora."""
    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await index_conversation(
                conn,
                gateway,
                tenant_id=tenant_id,
                conversation_db_id=conversation_db_id,
                customer_id=customer_id,
                exclude_inbox_ids=batch_ids,
                keep_days=settings.memory_retention_days,
            )
            await conn.commit()
            return await search_conversation(
                conn,
                gateway,
                tenant_id=tenant_id,
                customer_id=customer_id,
                query=text,
                recent=[m["content"] for m in transcript[-8:]],
            )
    except Exception as exc:  # sin vectores se busca por palabras en el historial
        logger.warning("conversation_vectors_failed", error=str(exc))
        return []


async def wait_for_quiet(
    settings: Settings,
    *,
    tenant_id: str,
    conversation_db_id: int | None,
    chat_id: str | None,
) -> None:
    """Espera a que el cliente termine de escribir: un pedido puede llegar en varios mensajes.

    Cada mensaje dispara su propia espera; el primero en tomar el turno atiende a todos.
    """
    quiet = settings.message_wait_seconds
    if quiet <= 0:
        return
    deadline = time.monotonic() + settings.message_wait_max_seconds
    while time.monotonic() < deadline:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                SELECT EXTRACT(EPOCH FROM (NOW() - MAX(i.created_at))) AS age
                FROM inbox_messages i
                JOIN conversations c ON c.id = i.conversation_id AND c.tenant_id = i.tenant_id
                WHERE i.tenant_id = %s AND i.status = 'pending'
                  AND (c.id = %s OR c.external_conversation_id = %s)
                """,
                (tenant_id, conversation_db_id, chat_id),
            )
            row = await cur.fetchone()
        age = None if row is None or row["age"] is None else float(str(row["age"]))
        if age is None or age >= quiet:
            return
        pending = quiet - age
        await asyncio.sleep(max(0.05, min(pending, deadline - time.monotonic())))


async def _last_reply_text(conn: Any, *, tenant_id: str, conversation_id: int) -> str:
    """Lo último que contestó el agente en esta conversación."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT payload_json FROM outbox_messages
            WHERE tenant_id = %s AND conversation_id = %s AND status <> 'failed'
            ORDER BY id DESC LIMIT 1
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    payload = dict(row["payload_json"] or {}) if row else {}
    return str(payload.get("text") or payload.get("caption") or "")


def _text_reply(text: str) -> dict[str, Any]:
    mode, payload = interactive_payload(text) or ("text", {"text": text})
    return {
        "delivery_mode": mode,
        "payload": payload,
        "fallback_template_name": "nova_seguimiento_general",
        "fallback_template_params": [text[:100] or "consulta"],
    }


# Lo que devuelve el turno cuando no llegó a correr (los llamadores ya conocen `no_pending`).
_CLAIM_STATUS = {
    "busy": "busy",
    "not_ready": "retry_scheduled",
    "empty": "no_pending",
    "exhausted": "failed",
}


def lease_seconds(settings: Settings) -> float:
    """Tiempo máximo de un turno: después se corta y otro proceso puede retomarlo."""
    turn = settings.turn_timeout_seconds or 120.0
    return turn + settings.inbox_lease_margin_seconds


async def _bound_transaction(conn: Any, lease: float) -> None:
    """Si el proceso se cuelga a mitad del turno, Postgres corta la sesión y suelta el bloqueo."""
    ms = int(lease * 1000)
    async with conn.cursor() as cur:
        await cur.execute(f"SET LOCAL idle_in_transaction_session_timeout = {ms}")
        await cur.execute(f"SET LOCAL statement_timeout = {ms}")


async def _conversation_by_chat(
    settings: Settings, *, tenant_id: str, chat_id: str | None
) -> int | None:
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT id FROM conversations WHERE tenant_id = %s AND external_conversation_id = %s",
            (tenant_id, chat_id),
        )
        row = await cur.fetchone()
    return None if row is None else int(str(row["id"]))


async def _claim_inbox(
    settings: Settings, *, tenant_id: str, conversation_id: int, wait: bool
) -> Attempt:
    """Registra el intento en una transacción corta y confirmada (Agente #9)."""
    async with get_db_connection(settings, register_pgvector=False) as conn:
        attempt = await register_attempt(
            conn,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            lease_seconds=lease_seconds(settings),
            max_attempts=settings.inbox_max_attempts,
            wait=wait,
        )
        escalated = False
        if attempt.status == "exhausted":
            escalated = await mark_failed(
                conn,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                code="attempts_exhausted",
                human_available=_has_human_destination(settings, tenant_id),
            )
        await conn.commit()
    if escalated:
        await _deliver_failure_handoff(
            settings, tenant_id=tenant_id, conversation_id=conversation_id
        )
    return attempt


def _has_human_destination(settings: Settings, tenant_id: str) -> bool:
    """Agente #10: hoy el único destino humano es el ARM del negocio."""
    return bool(arm_key_for_tenant(settings, tenant_id))


async def _deliver_failure_handoff(
    settings: Settings, *, tenant_id: str, conversation_id: int
) -> None:
    """Tras confirmar el handoff por fallo, avisa de verdad al destino y anota el resultado."""
    arm = build_default_arm(settings, tenant_id)
    try:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                    SELECT cu.phone_number, cu.business_scoped_user_id, c.handoff_requested_at,
                           c.customer_id, i.id AS inbox_id, i.external_message_id
                    FROM conversations c JOIN customers cu ON cu.id = c.customer_id
                        AND cu.tenant_id = c.tenant_id
                    JOIN inbox_messages i ON i.conversation_id = c.id AND i.tenant_id = c.tenant_id
                        AND i.customer_id = c.customer_id AND i.status = 'failed'
                    WHERE c.tenant_id = %s AND c.id = %s AND c.status = 'handoff'
                    ORDER BY i.id DESC LIMIT 1
                    """,
                (tenant_id, conversation_id),
            )
            row = await cur.fetchone()
        if row is None:
            return
        try:
            resource_id: str | None = build_resource_id(
                phone_number=str(row["phone_number"]) if row["phone_number"] else None,
                business_scoped_user_id=(
                    str(row["business_scoped_user_id"]) if row["business_scoped_user_id"] else None
                ),
            )
        except ValueError:
            resource_id = None
        started = row["handoff_requested_at"]
        stamp = int(started.timestamp()) if isinstance(started, datetime) else 0
        source = ActionSource(
            tenant_id,
            int(str(row["customer_id"])),
            conversation_id,
            int(str(row["inbox_id"])),
            str(row["external_message_id"]),
        )
        message_id = f"inbox-failed:{conversation_id}:{stamp}"
        with bind_arm_write_context(
            ArmWriteContext(source, resource_id, message_id, failure_handoff=True)
        ):
            status = await notify_human(
                ArmHumanDestination(arm) if arm is not None else None,
                tenant_id=tenant_id,
                resource_id=resource_id,
                summary="No pudimos procesar un mensaje del cliente; necesita una persona.",
                message_id=message_id,
            )
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await set_handoff_delivery(
                conn, tenant_id=tenant_id, conversation_id=conversation_id, delivery=status
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - queda `pending` y la alerta crítica ya salió
        logger.error(
            "failure_handoff_not_delivered",
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            error=type(exc).__name__,
        )


async def _record_turn_failure(
    settings: Settings,
    *,
    tenant_id: str,
    conversation_id: int,
    exc: BaseException,
    generation: int,
) -> None:
    human = _has_human_destination(settings, tenant_id)
    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            outcome = await record_failure(
                conn,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                error=exc,
                generation=generation,
                max_attempts=settings.inbox_max_attempts,
                human_available=human,
            )
            await conn.commit()
        if outcome == "failed" and human:
            await _deliver_failure_handoff(
                settings, tenant_id=tenant_id, conversation_id=conversation_id
            )
    except Exception as db_exc:  # noqa: BLE001 - el lease vence y el worker lo retoma
        logger.error(
            "inbox_failure_not_recorded",
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            error=type(db_exc).__name__,
        )


async def process_conversation_turn(
    *,
    settings: Settings,
    tenant_id: str,
    conversation_db_id: int | None = None,
    chat_id: str | None = None,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    use_default_arm: bool = True,
    enable_rag: bool | None = None,
    adapter: ChannelAdapter | None = None,
    media_http_client: httpx.AsyncClient | None = None,
    on_step: StepCallback | None = None,
    wait_for_lock: bool = True,
) -> dict[str, Any]:
    """Ejecuta un turno completo para una conversación con mensajes pendientes en inbox.

    Si la conversación ya está en `handoff`, `process_conversation_inbox` la silencia
    sin invocar al agente ni encolar en `outbox_messages`.
    """
    if conversation_db_id is None and not chat_id:
        raise ValueError("Se requiere conversation_db_id o chat_id")

    resolved_arm = (
        arm
        if arm is not None
        else (build_default_arm(settings, tenant_id) if use_default_arm else None)
    )
    if not settings.arm_enabled:
        resolved_arm = None
    resolved_rag = settings.semantic_memory_enabled and (
        (gateway is None) if enable_rag is None else enable_rag
    )

    meter = TokenMeter(gateway or get_model_gateway(settings))
    trace_id: str | None = None
    route_used: str | None = None
    model_used: str | None = None
    handoff_triggered = False
    outbox_results: list[dict[str, Any]] = []
    outbox_id: int | None = None

    def _emit(step: str, **extra: Any) -> None:
        if on_step is not None:
            on_step(step, extra)

    def _paso(entry: dict[str, Any]) -> None:
        _emit("paso", paso=entry)

    _emit("received")
    # Lo que pasa antes de que arranque el plazo del turno también queda en la traza.
    with track_turn(on_step=_paso) as before, step("entrada", "espera"):
        await wait_for_quiet(
            settings, tenant_id=tenant_id, conversation_db_id=conversation_db_id, chat_id=chat_id
        )

    conv_key = conversation_db_id
    if conv_key is None:
        conv_key = await _conversation_by_chat(settings, tenant_id=tenant_id, chat_id=chat_id)
    if conv_key is None:
        return {
            "status": "not_found",
            "chat_id": chat_id,
            "conversation_id": conversation_db_id,
            "trace_id": None,
            "outbox": [],
        }
    lease = lease_seconds(settings)
    claim = await _claim_inbox(
        settings, tenant_id=tenant_id, conversation_id=conv_key, wait=wait_for_lock
    )
    if claim.status != "claimed":
        return {
            "status": _CLAIM_STATUS[claim.status],
            "chat_id": chat_id,
            "conversation_id": conv_key,
            "trace_id": None,
            "outbox_id": None,
            "outbox": [],
        }

    try:
        async with asyncio.timeout(lease):
            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                open_postgres_graph(
                    gateway=meter,
                    settings=settings,
                    enable_rag=resolved_rag,
                    arm=resolved_arm,
                    conn=conn,
                ) as graph,
            ):
                await _bound_transaction(conn, lease)
                if not await owns_live_claim(
                    conn,
                    tenant_id=tenant_id,
                    conversation_id=conv_key,
                    generation=claim.generation,
                    message_ids=claim.message_ids,
                ):
                    return {
                        "status": "busy",
                        "chat_id": chat_id,
                        "conversation_id": conv_key,
                        "trace_id": None,
                        "outbox_id": None,
                        "outbox": [],
                    }
                async with conn.cursor() as cur:
                    if conversation_db_id is not None:
                        await cur.execute(
                            """
                            SELECT id, customer_id, external_conversation_id FROM conversations
                            WHERE tenant_id = %s AND id = %s
                            """,
                            (tenant_id, conversation_db_id),
                        )
                    else:
                        await cur.execute(
                            """
                            SELECT id, customer_id, external_conversation_id FROM conversations
                            WHERE tenant_id = %s AND external_conversation_id = %s
                            """,
                            (tenant_id, chat_id),
                        )
                    conv_row = await cur.fetchone()
                    if conv_row is None:
                        return {
                            "status": "not_found",
                            "chat_id": chat_id,
                            "conversation_id": conversation_db_id,
                            "trace_id": None,
                            "outbox": [],
                        }
                    conv_db_id = int(str(conv_row["id"]))
                    cust_db_id = int(str(conv_row["customer_id"]))
                    resolved_chat_id = str(conv_row["external_conversation_id"])
                    await cur.execute(
                        "SELECT phone_number, business_scoped_user_id FROM customers "
                        "WHERE id = %s AND tenant_id = %s",
                        (cust_db_id, tenant_id),
                    )
                    cust_row = await cur.fetchone()

                phone = (
                    str(cust_row["phone_number"]) if cust_row and cust_row["phone_number"] else None
                )
                bsuid = (
                    str(cust_row["business_scoped_user_id"])
                    if cust_row and cust_row["business_scoped_user_id"]
                    else None
                )
                try:
                    arm_resource_id: str | None = build_resource_id(
                        phone_number=phone, business_scoped_user_id=bsuid
                    )
                except ValueError:
                    arm_resource_id = None

                memory = LongTermMemoryService()
                memories = await memory.get_active_memories(
                    conn, tenant_id=tenant_id, customer_id=cust_db_id
                )
                customer_context = format_memories_for_prompt(memories)

                already_handoff = await is_conversation_in_handoff(
                    conn, tenant_id=tenant_id, conversation_id=conv_db_id
                )
                live_mode = await get_emergency_mode(conn, tenant_id=tenant_id)

                async def _langgraph_handler(
                    _conv_id: int,
                    batch_rows: list[dict[str, Any]],
                ) -> dict[str, Any] | None:
                    nonlocal trace_id, route_used, model_used, handoff_triggered
                    limited = await check_message_limit(
                        conn, settings, tenant_id=tenant_id, conversation_id=conv_db_id
                    )
                    if limited is not None:
                        if not limited:
                            return None
                        logger.warning("customer_rate_limited", conversation=conv_db_id)
                        await record_rate_limit(conn, tenant_id, conv_db_id)
                        return _text_reply(limited)
                    for row in batch_rows:
                        keys = row.get("stored_audio_keys") or []
                        if keys and not row.get("text_body"):
                            audio = storage.read_bytes(keys[-1])
                            with (
                                track_turn(on_step=_paso) as heard,
                                step("entrada", "transcripcion"),
                            ):
                                row["text_body"] = await transcribe_audio(audio, settings)
                            before.steps.extend(heard.steps)
                            # Lo dicho queda guardado: es parte de la conversación.
                            async with conn.cursor() as cur:
                                await cur.execute(
                                    "UPDATE inbox_messages SET text_body = %s "
                                    "WHERE tenant_id = %s AND id = %s",
                                    (row["text_body"] or None, tenant_id, row["id"]),
                                )

                    last_reply = await _last_reply_text(
                        conn, tenant_id=tenant_id, conversation_id=conv_db_id
                    )
                    # Tocar una opción vale lo mismo que escribirla.
                    picked = False
                    for row in batch_rows:
                        if choice := tapped(str(row.get("button_reply_id") or ""), last_reply):
                            row["text_body"], row["button_reply_id"] = choice[0], None
                            picked = choice[1]
                    inbound = build_turn(batch_rows, last_reply=last_reply)
                    notice = "\n\n".join(inbound.notices)
                    # En modos de emergencia decide el grafo, aunque no haya nada que interpretar.
                    if not inbound.needs_agent and live_mode.value == "normal":
                        return _text_reply(notice) if notice else None

                    joined_text = expand_numbers(inbound.text, last_reply)
                    picked = len(batch_rows) == 1 and (
                        picked or only_picks(inbound.text, last_reply)
                    )
                    btn_id = next(
                        (
                            str(m["button_reply_id"])
                            for m in reversed(batch_rows)
                            if m.get("button_reply_id")
                        ),
                        None,
                    )
                    if picked:
                        btn_id = PICK_ID
                    has_img = any(
                        m.get("message_type") == "image" and not m.get("failed_media")
                        for m in batch_rows
                    )
                    img_keys: list[str] = [
                        k for m in batch_rows for k in (m.get("stored_image_keys") or [])
                    ]
                    media_storage_key = img_keys[-1] if img_keys else None

                    transcript = await load_transcript(
                        conn,
                        tenant_id=tenant_id,
                        conversation_db_id=conv_db_id,
                        exclude_inbox_ids=[int(str(m["id"])) for m in batch_rows],
                        keep_days=settings.memory_retention_days,
                    )
                    related_past = (
                        await _related_past(
                            settings,
                            gateway or get_model_gateway(settings),
                            tenant_id=tenant_id,
                            conversation_db_id=conv_db_id,
                            customer_id=cust_db_id,
                            text=joined_text,
                            transcript=transcript,
                            batch_ids=[int(str(m["id"])) for m in batch_rows],
                        )
                        if resolved_rag and not confirms_erase(normalize(joined_text))
                        else []
                    )

                    memory_turn = await load_memory(
                        conn,
                        tenant_id=tenant_id,
                        customer_id=cust_db_id,
                        conversation_id=conv_db_id,
                        text=joined_text,
                        has_image=has_img,
                        last_reply=next(
                            (
                                m["content"]
                                for m in reversed(transcript)
                                if m["role"] == "assistant"
                            ),
                            "",
                        ),
                    )

                    past = await memory.get_recent_summaries(
                        conn, tenant_id=tenant_id, customer_id=cust_db_id
                    )
                    turn_context = "\n".join(
                        [customer_context, *(f"- [pedido anterior] {line}" for line in past)]
                    ).strip()
                    if memory_turn.forget:
                        turn_context, transcript, related_past = "", [], []
                        if graph.checkpointer and not isinstance(graph.checkpointer, bool):
                            await graph.checkpointer.adelete_thread(
                                make_thread_id(tenant_id, conv_db_id)
                            )

                    _emit("agent_start")
                    t0 = time.perf_counter()
                    source_row = next(
                        m for m in reversed(batch_rows) if m.get("external_message_id")
                    )
                    source = ActionSource(
                        tenant_id,
                        cust_db_id,
                        conv_db_id,
                        int(str(source_row["id"])),
                        str(source_row["external_message_id"]),
                    )
                    # Use the actual channel text and preceding response, not model-rewritten text.
                    # The domain flow still verifies the real cart or pending cancellation.
                    positive = has_customer_confirmation(inbound.text, last_reply)
                    write_context = ArmWriteContext(
                        source,
                        arm_resource_id,
                        source.message_id,
                        confirmed_purchase=positive,
                        confirmed_cancellation=positive and "cancel" in normalize(last_reply),
                    )
                    with (
                        bind_arm_write_context(write_context),
                        track_turn(settings.turn_timeout_seconds, on_step=_paso) as turn,
                    ):
                        turn_out = await run_agent_turn(
                            graph,
                            tenant_id=tenant_id,
                            conversation_id=conv_db_id,
                            customer_id=cust_db_id,
                            user_input=memory_turn.text,
                            button_reply_id=btn_id,
                            has_image=has_img,
                            media_storage_key=media_storage_key,
                            degradation_mode=live_mode.value,
                            resource_id=arm_resource_id,
                            message_id=source.message_id,
                            customer_context=turn_context,
                            transcript=transcript,
                            related_past=related_past,
                            topic_state=memory_turn.topic.as_state(),
                            topic_notice=memory_turn.notice,
                        )
                    # Se confirma junto con la respuesta: o quedan las dos o ninguna.
                    remembered_reply = await store_memory(
                        conn, memory_turn, turn_out, source_inbox_id=int(str(batch_rows[-1]["id"]))
                    )
                    # Solo se recuerda lo que confirmó el ARM (procedencia verificada).
                    for key, value in (turn_out.get("memory_note") or {}).items():
                        await memory.save_memory(
                            conn,
                            tenant_id=tenant_id,
                            customer_id=cust_db_id,
                            memory_key=str(key),
                            memory_value=str(value),
                            category="preference" if key == "entrega_preferida" else "context",
                            provenance="customer_stated"
                            if key == "le_interesa"
                            else "system_verified",
                        )
                    elapsed_ms = int((time.perf_counter() - t0) * 1000)

                    route_used = str(turn_out.get("route") or "atencion")
                    model_used = str(turn_out.get("model_used") or "unknown")
                    handoff_triggered = bool(turn_out.get("handoff_requested", False))
                    _emit(
                        "decided",
                        route=route_used,
                        route_reason=str(turn_out.get("route_reason") or ""),
                        route_source=str(turn_out.get("route_source") or "rule"),
                        model_used=model_used,
                        used_fallback=bool(turn_out.get("used_fallback", False)),
                        handoff=handoff_triggered,
                        specialists=list(turn_out.get("specialists_used") or []),
                        arm_calls=list(turn_out.get("arm_calls") or []),
                        latency_ms=elapsed_ms,
                    )

                    trace_id = await record_turn_trace(
                        conn,
                        TurnTraceInput(
                            tenant_id=tenant_id,
                            conversation_id=str(conv_db_id),
                            customer_id=str(cust_db_id),
                            turn_number=int(turn_out.get("turn_count") or 1),
                            route=route_used,
                            route_source=str(turn_out.get("route_source") or "rule"),
                            route_reason=str(turn_out.get("route_reason") or ""),
                            model_tier=str(turn_out.get("model_tier") or "small"),
                            model_used=model_used,
                            used_fallback=bool(turn_out.get("used_fallback", False)),
                            prompt_fingerprint=str(turn_out.get("prompt_fingerprint") or ""),
                            degradation_mode=str(
                                turn_out.get("degradation_mode") or live_mode.value
                            ),
                            handoff_requested=handoff_triggered,
                            latency_ms=elapsed_ms,
                            prompt_tokens=meter.prompt_tokens,
                            completion_tokens=meter.completion_tokens,
                            raw_input=joined_text,
                            steps=[*before.steps, *turn.steps],
                            raw_output=str(turn_out.get("reply_text") or ""),
                        ),
                    )

                    if handoff_triggered:
                        await escalate_conversation_to_human(
                            conn,
                            tenant_id=tenant_id,
                            conversation_id=conv_db_id,
                            customer_id=cust_db_id,
                            reason=str(turn_out.get("route_reason") or "handoff_requested"),
                            trigger=f"button:{btn_id}" if btn_id else "agent_router",
                            recent_messages=[joined_text] if joined_text else [],
                        )

                    reply_text = remembered_reply
                    if notice and reply_text:
                        reply_text = f"{notice}\n\n{reply_text}"
                    outbound_img = turn_out.get("outbound_image")
                    if isinstance(outbound_img, dict) and (
                        outbound_img.get("image_base64") or outbound_img.get("image_url")
                    ):
                        return {
                            "delivery_mode": "image",
                            "payload": {
                                "image_base64": outbound_img.get("image_base64"),
                                "image_url": outbound_img.get("image_url"),
                                "mime_type": outbound_img.get("mime_type") or "image/png",
                                "caption": reply_text,
                            },
                            "fallback_template_name": "nova_seguimiento_general",
                            "fallback_template_params": [reply_text[:100] or "consulta"],
                        }
                    return _text_reply(reply_text)

                storage = get_storage_backend(settings)
                outbox_id = await process_conversation_inbox(
                    conn,
                    tenant_id=tenant_id,
                    conversation_db_id=conv_db_id,
                    handler=_langgraph_handler,
                    storage=storage,
                    media_http_client=media_http_client,
                    claimed_ids=claim.message_ids,
                )

                await conn.commit()
    except Exception as exc:
        # El turno se deshizo entero (memoria, checkpoint, outbox): queda el intento registrado.
        await _record_turn_failure(
            settings,
            tenant_id=tenant_id,
            conversation_id=conv_key,
            exc=exc,
            generation=claim.generation,
        )
        raise

    # La respuesta sale DESPUÉS del commit: un envío nunca queda atado a un turno deshecho.
    if outbox_id is not None:
        _emit("outbox")
        resolved_adapter: ChannelAdapter | None = adapter
        if resolved_adapter is None and settings.kapso_api_key.get_secret_value().strip():
            resolved_adapter = KapsoAdapter(settings_for_tenant(settings, tenant_id))
        if resolved_adapter is not None:
            try:
                async with get_db_connection(settings, register_pgvector=False) as send_conn:
                    outbox_results = await dispatch_outbox_batch(
                        send_conn,
                        tenant_id=tenant_id,
                        adapter=resolved_adapter,
                        only_ids=[outbox_id],
                        commit_each=True,
                    )
            except Exception as exc:  # noqa: BLE001 - queda pendiente para el worker de salida
                logger.warning(
                    "outbox_send_deferred", outbox_id=outbox_id, error=type(exc).__name__
                )

    if already_handoff and outbox_id is None:
        return {
            "status": "handoff_silenced",
            "chat_id": resolved_chat_id,
            "conversation_id": conv_db_id,
            "trace_id": None,
            "outbox_id": None,
            "outbox": [],
        }

    return {
        "status": "processed" if outbox_id is not None else "no_pending",
        "chat_id": resolved_chat_id,
        "conversation_id": conv_db_id,
        "trace_id": trace_id,
        "route": route_used,
        "model_used": model_used,
        "handoff_requested": handoff_triggered,
        "outbox_id": outbox_id,
        "outbox": outbox_results,
    }


async def process_webhook_turn(
    *,
    tenant_id: str,
    conversation_db_id: int,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    adapter: ChannelAdapter | None = None,
    settings: Settings | None = None,
    wait_for_lock: bool = True,
) -> dict[str, Any] | None:
    """Tarea en segundo plano disparada por `POST /webhooks/kapso` y por el worker."""
    settings = settings or get_settings()
    try:
        return await process_conversation_turn(
            settings=settings,
            tenant_id=tenant_id,
            conversation_db_id=conversation_db_id,
            gateway=gateway,
            arm=arm,
            adapter=adapter,
            wait_for_lock=wait_for_lock,
        )
    except Exception as exc:  # noqa: BLE001 - el mensaje queda recuperable en inbox/outbox
        logger.error(
            "webhook_turn_processing_failed",
            tenant_id=tenant_id,
            conversation_id=conversation_db_id,
            error=type(exc).__name__,
        )
        return None


async def sweep_inbox(
    settings: Settings | None = None,
    *,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    adapter: ChannelAdapter | None = None,
    limit: int = 50,
) -> int:
    """Un barrido del worker: atiende pendientes listos y leases vencidos (Agente #9).

    Respeta la espera de silencio y los reintentos en espera; varias instancias pueden barrer
    a la vez (el bloqueo por conversación decide quién atiende).
    """
    cfg = settings or get_settings()
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        ready = await ready_conversations(conn, quiet_seconds=cfg.message_wait_seconds, limit=limit)
    if not ready:
        return 0
    gate = asyncio.Semaphore(cfg.inbox_worker_concurrency)

    async def _one(tenant_id: str, conversation_id: int) -> bool:
        async with gate:
            res = await process_webhook_turn(
                tenant_id=tenant_id,
                conversation_db_id=conversation_id,
                gateway=gateway,
                arm=arm,
                adapter=adapter,
                settings=cfg,
                wait_for_lock=False,
            )
        return bool(res and res.get("status") in {"processed", "handoff_silenced", "no_pending"})

    done = await asyncio.gather(*(_one(t, c) for t, c in ready))
    return sum(done)


async def recover_pending_inbox_conversations(
    settings: Settings | None = None,
    *,
    tenant_id: str | None = None,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    adapter: ChannelAdapter | None = None,
) -> int:
    """Primer barrido al arrancar (compatibilidad): lo mismo que hace el worker continuo."""
    del tenant_id  # el barrido atiende a todos los negocios
    return await sweep_inbox(settings, gateway=gateway, arm=arm, adapter=adapter)


def inbox_worker_enabled(settings: Settings) -> bool:
    """En desarrollo hay que pedirlo: el simulador decide cuándo se procesa cada mensaje."""
    if settings.inbox_worker_seconds is None:
        return settings.nova_env != "development"
    return settings.inbox_worker_seconds > 0


async def run_inbox_worker(settings: Settings) -> None:
    """Worker continuo: la recuperación no depende de reiniciar el servicio."""
    pause = settings.inbox_worker_seconds or 5
    while True:
        try:
            await sweep_inbox(settings)
        except Exception as exc:  # noqa: BLE001 - se reintenta en el siguiente barrido
            logger.warning("inbox_sweep_failed", error=type(exc).__name__)
        await asyncio.sleep(pause)
