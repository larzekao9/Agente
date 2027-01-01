"""Servicio común de ejecución de turnos (webhook real de Kapso y simulador).

Unifica en un solo lugar el ciclo completo:
  inbox (con lock por conversación y descarga de adjuntos)
  -> cerebro con herramientas (o respuesta fija en emergencia o sin ARM)
  -> traza auditable (record_turn_trace)
  -> pase a persona (escalate_conversation_to_human)
  -> outbox_messages (texto o imagen)
  -> envío por ChannelAdapter (KapsoAdapter si hay KAPSO_API_KEY).
"""

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from nova.agente import moneda, puede_atender, turno_con_herramientas
from nova.arm.cache import CachedArmOrderSystem
from nova.arm.client import ArmOrderSystem, OrderSystem
from nova.arm.identidad import resolver_resource_id
from nova.channel import repository
from nova.channel.aviso_arm import avisar_en_segundo_plano, leer_aviso_sin_riesgo
from nova.channel.dispatcher import dispatch_outbox_batch, process_conversation_inbox
from nova.channel.escribiendo import escribiendo
from nova.channel.inbound import GREETING, NOTICES, build_turn
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.models import ChannelAdapter
from nova.channel.negocios import (
    asegurar_cargado,
    conversaciones_del_mes,
    es_conversacion_nueva_hoy,
    modo_del_negocio,
    registro,
)
from nova.channel.tenants import arm_key_for_tenant, settings_for_tenant
from nova.channel.transcribe import transcribe_audio
from nova.config import Settings, get_settings, omitir_simulados
from nova.context.memory import LongTermMemoryService, format_memories_for_prompt
from nova.context.transcript import load_transcript
from nova.context.vectors import index_conversation, search_conversation
from nova.execution.choices import (
    PICK_ID,
    SAY_PREFIX,
    expand_numbers,
    interactive_payload,
    only_picks,
    tapped,
)
from nova.execution.receipt_extractor import ClaudeVisionReceiptExtractor
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ModelGateway, get_model_gateway
from nova.infra.storage import get_storage_backend
from nova.memory.long_term import confirms_erase
from nova.memory.store import record_rate_limit
from nova.memory.turn import load_memory, store_memory
from nova.ops.degradation import DegradationMode
from nova.ops.observability import TurnTraceInput, get_emergency_mode, record_turn_trace
from nova.ops.salud_ia import (
    MAX_FALLAS_PROPIAS,
    EnEspera,
    anotar_falla,
    ia_caida,
    olvidar_fallas,
)
from nova.ops.token_meter import TokenMeter
from nova.ops.turn_stats import step, track_turn
from nova.orchestration.fila import la_fila
from nova.orchestration.sin_cerebro import responder_sin_cerebro, tema_intacto
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from nova.security.handoff import escalate_conversation_to_human, is_conversation_in_handoff
from nova.security.molestia import (
    MOTIVO_CORTE,
    anotar_turno,
    hay_que_avisar,
    hay_que_cortar,
    mensaje_de_aviso,
    mensaje_de_corte,
)
from nova.security.rate_limit import check_message_limit
from nova.texto import normalize

logger = structlog.get_logger(__name__)

StepCallback = Callable[[str, dict[str, Any]], None]


def _message_id(batch_rows: list[dict[str, Any]], conversation_id: int) -> str:
    """El id del primer mensaje del lote del cliente: estable al reprocesar aunque lleguen más."""
    for row in batch_rows:
        if row.get("external_message_id"):
            return str(row["external_message_id"])
    return f"conv{conversation_id}:inbox{batch_rows[0]['id'] if batch_rows else 0}"


def build_default_arm(
    settings: Settings,
    tenant_id: str,
    *,
    permitir_global_sin_registro: bool = True,
) -> ArmOrderSystem | None:
    """Construye el cliente del ARM con la clave del negocio, si está configurada."""
    key = arm_key_for_tenant(
        settings, tenant_id, permitir_global_sin_registro=permitir_global_sin_registro
    )
    if not key:
        return None
    return CachedArmOrderSystem(settings=settings, api_key=key)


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
    if not settings.memoria_vectorial:
        return []
    try:
        async with (
            asyncio.timeout(settings.memoria_vectorial_segundos),
            get_db_connection(settings, register_pgvector=False) as conn,
        ):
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
              AND payload_json->>'aviso' IS DISTINCT FROM 'espera'
            ORDER BY id DESC LIMIT 1
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    payload = dict(row["payload_json"] or {}) if row else {}
    return str(payload.get("text") or payload.get("caption") or "")


def reply_payload(reply_text: str, turn_out: dict[str, Any]) -> dict[str, Any]:
    """Cómo sale la respuesta: lista para tocar, botones (con foto arriba), imagen o texto."""
    imagen = turn_out.get("outbound_image")
    if not (isinstance(imagen, dict) and (imagen.get("image_base64") or imagen.get("image_url"))):
        imagen = None
    # El QR (image_base64) nunca va de encabezado con botones: WhatsApp lo recorta y no se lee.
    if imagen is not None and imagen.get("image_base64"):
        return {
            "delivery_mode": "image",
            "payload": {
                "image_base64": imagen.get("image_base64"),
                "image_url": imagen.get("image_url"),
                "mime_type": imagen.get("mime_type") or "image/png",
                "caption": reply_text,
            },
            "fallback_template_name": "nova_seguimiento_general",
            "fallback_template_params": [reply_text[:100] or "consulta"],
        }
    botones = [str(b) for b in turn_out.get("reply_buttons") or [] if str(b).strip()][:3]
    tocable = interactive_payload(reply_text)
    # Una lista numerada ya se toca; si no, las opciones del agente van como botones.
    if botones and not (tocable and tocable[0] == "list"):
        return _buttons_reply(reply_text, botones, imagen)
    if imagen is not None:
        return {
            "delivery_mode": "image",
            "payload": {
                "image_base64": imagen.get("image_base64"),
                "image_url": imagen.get("image_url"),
                "mime_type": imagen.get("mime_type") or "image/png",
                "caption": reply_text,
            },
            "fallback_template_name": "nova_seguimiento_general",
            "fallback_template_params": [reply_text[:100] or "consulta"],
        }
    return _text_reply(reply_text)


def _buttons_reply(text: str, botones: list[str], imagen: dict[str, Any] | None) -> dict[str, Any]:
    """Respuesta con botones para contestar con un toque; la foto, si hay, va de encabezado."""
    payload: dict[str, Any] = {
        "text": text,
        "body_text": text,
        "buttons": [{"id": f"{SAY_PREFIX}{b}", "title": b} for b in botones],
    }
    if imagen:
        payload["header_image"] = {
            "image_url": imagen.get("image_url"),
            "image_base64": imagen.get("image_base64"),
            "mime_type": imagen.get("mime_type") or "image/png",
        }
    return {
        "delivery_mode": "buttons",
        "payload": payload,
        "fallback_template_name": "nova_seguimiento_general",
        "fallback_template_params": [text[:100] or "consulta"],
    }


AVISO_ESPERA = {
    "usted": (
        "¡Gracias por escribirnos! Ahora mismo tenemos una demora en el sistema.\n\n"
        "Su mensaje ya quedó anotado y le respondemos por aquí apenas vuelva. "
        "No hace falta que lo escriba de nuevo."
    ),
    "tu": (
        "¡Gracias por escribirnos! Ahora mismo tenemos una demora en el sistema.\n\n"
        "Tu mensaje ya quedó anotado y te respondemos por aquí apenas vuelva. "
        "No hace falta que lo escribas de nuevo."
    ),
}


async def _esperar_si_se_puede(gateway: Any, conv_db_id: int) -> None:
    """Falló la IA: si está caída, o si vale la pena reintentar, el mensaje vuelve a la cola.

    Si la IA contesta a otros y esta conversación falla siempre, no se lanza nada y sigue el pase
    a una persona.
    """
    ping = getattr(gateway, "ping", None)
    if ping is None:
        return
    if ia_caida() or not await ping():
        raise EnEspera(ia_caida=True)
    if anotar_falla(conv_db_id) < MAX_FALLAS_PROPIAS:
        raise EnEspera(ia_caida=False)
    olvidar_fallas(conv_db_id)


async def _avisar_espera(
    conn: Any,
    settings: Settings,
    adapter: ChannelAdapter | None,
    *,
    tenant_id: str,
    conv_db_id: int,
) -> list[dict[str, Any]]:
    """Un solo aviso por espera: la clave es el primer mensaje que quedó sin atender."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT MIN(id) AS primero FROM inbox_messages "
            "WHERE tenant_id = %s AND conversation_id = %s AND status = 'pending'",
            (tenant_id, conv_db_id),
        )
        fila = await cur.fetchone()
    if not fila or fila["primero"] is None:
        return []
    texto = AVISO_ESPERA[settings.agent_trato]
    aviso_id = await repository.enqueue_outbox_message(
        conn,
        tenant_id=tenant_id,
        conversation_db_id=conv_db_id,
        idempotency_key=f"aviso-espera:{conv_db_id}:{fila['primero']}",
        delivery_mode="text",
        payload={"text": texto, "aviso": "espera"},
        author_role="system",
    )
    await conn.commit()
    if aviso_id is None or adapter is None:
        return []
    enviados = await dispatch_outbox_batch(
        conn, tenant_id=tenant_id, adapter=adapter, only_ids=[aviso_id]
    )
    await conn.commit()
    return enviados


def _pasar_por_falla(
    settings: Settings, motivo: str, topic_state: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Sin el cerebro no se improvisa: aviso fijo y el chat queda para una persona."""
    return {
        "route": "handoff",
        "route_source": "claude_error",
        "route_reason": motivo,
        "model_tier": "tools",
        "model_used": settings.anthropic_model,
        "used_fallback": True,
        "handoff_requested": True,
        "handoff_reason": motivo,
        "reply_text": (
            "Tuve un inconveniente técnico. Ya avisé a una persona del equipo para que siga "
            "la atención por aquí."
        ),
        "commerce_action": "handoff_error",
        **tema_intacto(topic_state),
    }


async def _info_de_la_tienda(arm: OrderSystem | None, tenant_id: str) -> tuple[str, str]:
    """Nombre y rubro de la tienda; vacíos si el ARM no responde."""
    if arm is None:
        return "", ""
    try:
        info = await arm.get_business_info(tenant_id=tenant_id)
    except Exception:  # noqa: BLE001 — sin el ARM quedan los textos cortos
        return "", ""
    return str(info.nombre or "").strip(), str(info.rubro or "").strip()


async def _nombre_de_la_tienda(arm: OrderSystem | None, tenant_id: str) -> str:
    return (await _info_de_la_tienda(arm, tenant_id))[0]


async def _saludo_de_la_tienda(
    arm: OrderSystem | None, tenant_id: str, agente_nombre: str = ""
) -> str:
    """Ante un sticker o un emoji solo: recordar dónde escribió el cliente y qué vendemos."""
    nombre, rubro = await _info_de_la_tienda(arm, tenant_id)
    quien = agente_nombre.strip() or "el asistente"
    if not nombre:
        return GREETING
    vende = f": vendemos {rubro}" if rubro else ""
    return f"Le escribe {quien} de *{nombre}*{vende}. ¿Qué producto busca o en qué le ayudo?"


_RIGOR_MODO = {
    DegradationMode.NORMAL: 0,
    DegradationMode.READ_ONLY: 1,
    DegradationMode.NO_LLM: 2,
    DegradationMode.HUMAN_ONLY: 3,
    DegradationMode.OFF: 4,
}


def _combinar_modos(a: DegradationMode, b: DegradationMode) -> DegradationMode:
    return a if _RIGOR_MODO[a] >= _RIGOR_MODO[b] else b


def _text_reply(text: str) -> dict[str, Any]:
    mode, payload = interactive_payload(text) or ("text", {"text": text})
    return {
        "delivery_mode": mode,
        "payload": payload,
        "fallback_template_name": "nova_seguimiento_general",
        "fallback_template_params": [text[:100] or "consulta"],
    }


async def process_conversation_turn(
    *,
    settings: Settings,
    tenant_id: str,
    conversation_db_id: int | None = None,
    chat_id: str | None = None,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    use_default_arm: bool = True,
    adapter: ChannelAdapter | None = None,
    media_http_client: httpx.AsyncClient | None = None,
    on_step: StepCallback | None = None,
) -> dict[str, Any]:
    """Ejecuta un turno completo para una conversación con mensajes pendientes en inbox.

    Si la conversación ya está en `handoff`, `process_conversation_inbox` la silencia
    sin invocar al agente ni encolar en `outbox_messages`.
    """
    if conversation_db_id is None and not chat_id:
        raise ValueError("Se requiere conversation_db_id o chat_id")

    settings = settings_for_tenant(settings, tenant_id)
    moneda.usar_la_de(tenant_id)

    resolved_arm = (
        arm
        if arm is not None
        else (build_default_arm(settings, tenant_id) if use_default_arm else None)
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

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            if conversation_db_id is not None:
                await cur.execute(
                    """
                    SELECT id, external_conversation_id FROM conversations
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (tenant_id, conversation_db_id),
                )
            else:
                await cur.execute(
                    """
                    SELECT id, external_conversation_id FROM conversations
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
            resolved_chat_id = str(conv_row["external_conversation_id"])

        # Tomar el bloqueo del turno antes de leer el cliente: evita usar una ficha vieja si
        # ocurre una fusión justo antes de empezar el turno.
        await acquire_conversation_turn_lock(
            conn, tenant_id=tenant_id, conversation_id=conv_db_id, wait=True
        )

        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT customer_id FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conv_db_id),
            )
            conv_locked = await cur.fetchone()
            if conv_locked is None:
                return {
                    "status": "not_found",
                    "chat_id": chat_id,
                    "conversation_id": conversation_db_id,
                    "trace_id": None,
                    "outbox": [],
                }
            cust_db_id = int(str(conv_locked["customer_id"]))
            await cur.execute(
                "SELECT phone_number, business_scoped_user_id FROM customers WHERE id = %s",
                (cust_db_id,),
            )
            cust_row = await cur.fetchone()

        phone = str(cust_row["phone_number"]) if cust_row and cust_row["phone_number"] else None
        bsuid = (
            str(cust_row["business_scoped_user_id"])
            if cust_row and cust_row["business_scoped_user_id"]
            else None
        )
        try:
            arm_resource_id: str | None = await resolver_resource_id(
                conn,
                tenant_id=tenant_id,
                customer_id=cust_db_id,
                phone_number=phone,
                business_scoped_user_id=bsuid,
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
        reg = registro()
        ajustes_neg, _canal_neg = reg.por_tenant.get(tenant_id, (None, None))
        modo_neg = "normal"
        if ajustes_neg is not None:
            consumo = await conversaciones_del_mes(
                conn, tenant_id=tenant_id, zona_horaria=ajustes_neg.zona_horaria
            )
            es_nueva = await es_conversacion_nueva_hoy(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_db_id,
                zona_horaria=ajustes_neg.zona_horaria,
            )
            modo_neg = modo_del_negocio(
                ajustes_neg,
                reg.plataforma_pausada,
                datetime.now(UTC),
                consumo,
                es_nueva_hoy=es_nueva,
            )
        if modo_neg == "silencio":
            batch_sil = await repository.fetch_pending_inbox_batch(
                conn, tenant_id=tenant_id, conversation_db_id=conv_db_id
            )
            if batch_sil:
                await repository.mark_inbox_processed(
                    conn,
                    tenant_id=tenant_id,
                    message_ids=[int(m["id"]) for m in batch_sil],
                    batch_id="silencio",
                )
            await conn.commit()
            if resolved_arm is not None and arm_resource_id:
                aviso_sil = await leer_aviso_sin_riesgo(
                    conn, tenant_id=tenant_id, conversation_id=conv_db_id
                )
                if aviso_sil is not None:
                    avisar_en_segundo_plano(
                        resolved_arm,
                        tenant_id=tenant_id,
                        conversation_id=conv_db_id,
                        resource_id=arm_resource_id,
                        datos=aviso_sil,
                    )
            return {
                "status": "silenced",
                "chat_id": resolved_chat_id,
                "conversation_id": conv_db_id,
                "trace_id": None,
                "outbox_id": None,
                "outbox": [],
            }
        if modo_neg == "personas":
            live_mode = _combinar_modos(live_mode, DegradationMode.HUMAN_ONLY)

        async def _cortar(seguidos: int) -> dict[str, Any]:
            """Quien solo molesta: despedida y la conversación queda callada para el agente."""
            await escalate_conversation_to_human(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_db_id,
                customer_id=cust_db_id,
                reason=f"{MOTIVO_CORTE}: {seguidos} mensajes seguidos fuera de tema",
                trigger=MOTIVO_CORTE,
            )
            logger.warning("conversacion_cortada", conversation_id=conv_db_id, seguidos=seguidos)
            return _text_reply(
                mensaje_de_corte(await _nombre_de_la_tienda(resolved_arm, tenant_id))
            )

        resolved_adapter: ChannelAdapter | None = adapter
        if resolved_adapter is None and settings.kapso_api_key.get_secret_value().strip():
            resolved_adapter = KapsoAdapter(settings_for_tenant(settings, tenant_id))

        async def _avisando_que_escribe(
            conv_id: int, batch_rows: list[dict[str, Any]]
        ) -> dict[str, Any] | None:
            ultimo = str(batch_rows[-1].get("external_message_id") or "") if batch_rows else ""
            async with escribiendo(resolved_adapter, ultimo):
                return await _turn_handler(conv_id, batch_rows)

        async def _turn_handler(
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
                    with track_turn(on_step=_paso) as heard, step("entrada", "transcripcion"):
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
            # En modos de emergencia responde el código, aunque no haya nada que interpretar.
            if not inbound.needs_agent and live_mode.value == "normal":
                # Stickers sueltos y mensajes que no se pueden abrir cuentan como fuera de tema.
                if inbound.notices and set(inbound.notices) <= {GREETING, NOTICES["unknown"]}:
                    seguidos = await anotar_turno(
                        conn, tenant_id=tenant_id, conversation_id=conv_db_id, peso=1
                    )
                    if hay_que_cortar(seguidos):
                        return await _cortar(seguidos)
                    if hay_que_avisar(seguidos, 1):
                        return _text_reply(
                            mensaje_de_aviso(await _nombre_de_la_tienda(resolved_arm, tenant_id))
                        )
                if inbound.notices == [GREETING]:
                    notice = await _saludo_de_la_tienda(
                        resolved_arm, tenant_id, settings.agente_nombre
                    )
                # El mismo aviso dos veces seguidas no ayuda: el cliente ya lo leyó.
                if notice and notice.strip() == last_reply.strip():
                    return None
                return _text_reply(notice) if notice else None

            joined_text = expand_numbers(inbound.text, last_reply)
            picked = len(batch_rows) == 1 and (picked or only_picks(inbound.text, last_reply))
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
                m.get("message_type") == "image" and not m.get("failed_media") for m in batch_rows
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
                if settings.memoria_vectorial and not confirms_erase(normalize(joined_text))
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
                    (m["content"] for m in reversed(transcript) if m["role"] == "assistant"), ""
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

            _emit("agent_start")
            t0 = time.perf_counter()
            with track_turn(settings.turn_timeout_seconds, on_step=_paso) as turn:
                turn_out: dict[str, Any] | None = None
                if (
                    resolved_arm is not None
                    and arm_resource_id
                    and puede_atender(settings, has_image=has_img, degradation_mode=live_mode.value)
                ):
                    foto_bytes: bytes | None = None
                    foto_error = False
                    if has_img and media_storage_key:
                        try:
                            foto_bytes = storage.read_bytes(media_storage_key)
                        except OSError as exc:
                            logger.error(
                                "foto_storage_read_failed",
                                storage_key=media_storage_key,
                                error=str(exc),
                            )
                            foto_error = True
                    if foto_error:
                        turn_out = {
                            "route": "herramientas",
                            "route_source": "media_error",
                            "route_reason": "foto_no_legible",
                            "model_tier": "tools",
                            "model_used": settings.anthropic_model,
                            "used_fallback": False,
                            "handoff_requested": False,
                            "reply_text": (
                                "No pude leer tu foto. ¿Puedes enviarla de nuevo en JPG o PNG?"
                            ),
                            "commerce_action": "receipt_read_error",
                            **tema_intacto(memory_turn.topic.as_state()),
                        }
                    else:
                        extractor = ClaudeVisionReceiptExtractor(settings) if foto_bytes else None
                        has_loc = any(m.get("message_type") == "location" for m in batch_rows)
                        ultimo_err: Exception | None = None
                        for intento in range(2):
                            try:
                                turn_out = await turno_con_herramientas(
                                    gateway=meter,
                                    arm=resolved_arm,
                                    settings=settings,
                                    tenant_id=tenant_id,
                                    resource_id=arm_resource_id,
                                    message_id=_message_id(batch_rows, conv_db_id),
                                    user_input=memory_turn.text,
                                    transcript=transcript,
                                    related_past=related_past,
                                    customer_context=turn_context,
                                    topic_state=memory_turn.topic.as_state(),
                                    foto=foto_bytes,
                                    extractor=extractor,
                                    button_reply_id=btn_id,
                                    has_location=has_loc,
                                    solo_lectura=(live_mode.value == "read_only"),
                                    aviso_memoria=memory_turn.notice,
                                )
                                ultimo_err = None
                                break
                            except Exception as exc:  # reintentar una vez y luego pasar a persona
                                ultimo_err = exc
                                logger.warning(
                                    "herramientas_no_disponible",
                                    intento=intento + 1,
                                    error=str(exc.__cause__ or exc)[:300],
                                )
                                # Con la IA caída, insistir solo ocupa un cupo que otro necesita.
                                probar = getattr(meter, "ping", None)
                                if ia_caida() or (probar and not await probar()):
                                    break
                        if turn_out is None and ultimo_err is not None:
                            await _esperar_si_se_puede(meter, conv_db_id)
                            turn_out = _pasar_por_falla(
                                settings, "claude_no_disponible", memory_turn.topic.as_state()
                            )
                if turn_out is None:
                    motivo = (
                        "sin_arm"
                        if live_mode.value in ("normal", "read_only")
                        and (resolved_arm is None or not arm_resource_id)
                        else ""
                    )
                    turn_out = responder_sin_cerebro(
                        live_mode,
                        settings,
                        motivo=motivo,
                        topic_state=memory_turn.topic.as_state(),
                    )
            # Se confirma junto con la respuesta: o quedan las dos o ninguna.
            remembered_reply = await store_memory(
                conn, memory_turn, turn_out, source_inbox_id=int(str(batch_rows[-1]["id"]))
            )
            # Solo se recuerda lo que confirmó el ARM (procedencia verificada por el sistema).
            for key, value in (turn_out.get("memory_note") or {}).items():
                await memory.save_memory(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=cust_db_id,
                    memory_key=str(key),
                    memory_value=str(value),
                    category="preference" if key == "entrega_preferida" else "context",
                    provenance=(
                        "customer_stated"
                        if key in ("le_interesa", "nombre_cliente")
                        else "system_verified"
                    ),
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
                    degradation_mode=str(turn_out.get("degradation_mode") or live_mode.value),
                    handoff_requested=handoff_triggered,
                    guardrail_flags=list(turn_out.get("guardrail_flags") or []),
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

            peso = int(turn_out.get("fuera_de_tema") or 0)
            seguidos = await anotar_turno(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_db_id,
                peso=peso,
                avance=peso == 0
                and bool(
                    turn_out.get("pending_cart")
                    or turn_out.get("commerce_action") == "order_created"
                ),
            )
            if hay_que_cortar(seguidos) and not handoff_triggered:
                return await _cortar(seguidos)
            if hay_que_avisar(seguidos, peso) and not handoff_triggered:
                return _text_reply(
                    mensaje_de_aviso(await _nombre_de_la_tienda(resolved_arm, tenant_id))
                )

            reply_text = remembered_reply
            if notice and reply_text:
                reply_text = f"{notice}\n\n{reply_text}"
            salida_turno = reply_payload(reply_text, turn_out)
            if turn_out.get("escribio_arm"):
                salida_turno["escribio_arm"] = True
            return salida_turno

        storage = get_storage_backend(settings)
        try:
            outbox_id = await process_conversation_inbox(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_db_id,
                handler=_avisando_que_escribe,
                storage=storage,
                media_http_client=media_http_client,
                permitir_liberar_handoff=(modo_neg != "personas"),
            )
        except EnEspera as espera:
            # Se deshace todo el turno: los mensajes siguen pendientes y esa es la cola.
            await conn.rollback()
            avisos = []
            if espera.ia_caida:
                avisos = await _avisar_espera(
                    conn, settings, resolved_adapter, tenant_id=tenant_id, conv_db_id=conv_db_id
                )
            return {
                "status": "en_espera",
                "ia_caida": espera.ia_caida,
                "chat_id": resolved_chat_id,
                "conversation_id": conv_db_id,
                "trace_id": None,
                "outbox": avisos,
            }
        olvidar_fallas(conv_db_id)

        if outbox_id is not None:
            await repository.discard_wait_notices(
                conn, tenant_id=tenant_id, conversation_id=conv_db_id
            )
        await conn.commit()

        if outbox_id is not None:
            _emit("outbox")
            if resolved_adapter is not None:
                try:
                    outbox_results = await dispatch_outbox_batch(
                        conn,
                        tenant_id=tenant_id,
                        adapter=resolved_adapter,
                        conversation_id=conv_db_id,
                        skip_simulated=omitir_simulados(settings) if adapter is None else False,
                    )
                except Exception as exc:  # noqa: BLE001 - queda pendiente para outbox_worker
                    logger.warning("turn_outbox_dispatch_failed", error=str(exc)[:200])
                    await conn.rollback()
        aviso_arm: dict[str, Any] | None = None
        if (
            resolved_arm is not None
            and arm_resource_id
            and (outbox_id is not None or already_handoff)
        ):
            # Estado y último mensaje leídos de la base: el turno no sabe si una persona la tomó.
            aviso_arm = await leer_aviso_sin_riesgo(
                conn, tenant_id=tenant_id, conversation_id=conv_db_id
            )

    # G-B5 / D10: avisar al ARM en segundo plano sin bloquear el turno ni propagar errores.
    if aviso_arm is not None and resolved_arm is not None and arm_resource_id:
        avisar_en_segundo_plano(
            resolved_arm,
            tenant_id=tenant_id,
            conversation_id=conv_db_id,
            resource_id=arm_resource_id,
            datos=aviso_arm,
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
) -> dict[str, Any] | None:
    """Tarea en segundo plano disparada por `POST /webhooks/kapso`."""
    settings = get_settings()
    fila = la_fila(settings.turnos_a_la_vez, settings.turnos_por_negocio)
    clave = (tenant_id, conversation_db_id)
    if not fila.anotar(clave):
        return None
    try:
        # Se espera a que termine de escribir antes de ocupar un cupo.
        try:
            await wait_for_quiet(
                settings, tenant_id=tenant_id, conversation_db_id=conversation_db_id, chat_id=None
            )
        except BaseException:
            fila.borrar(clave)
            raise
        async with fila.turno(clave):
            return await process_conversation_turn(
                settings=settings,
                tenant_id=tenant_id,
                conversation_db_id=conversation_db_id,
                gateway=gateway,
                arm=arm,
                adapter=adapter,
            )
    except Exception as exc:  # noqa: BLE001 - el mensaje queda recuperable en inbox/outbox
        logger.error(
            "webhook_turn_processing_failed",
            tenant_id=tenant_id,
            conversation_id=conversation_db_id,
            error=str(exc),
        )
        return None


MAX_RESCATES = 3


async def rescatar_pendientes(settings: Settings, intentos: dict[tuple[str, int], int]) -> int:
    """Atiende los mensajes que quedaron sin respuesta (una caída de la base, un reinicio).

    `intentos` evita insistir sin fin con un mensaje que siempre falla: la clave lleva el último
    mensaje, así uno nuevo del mismo cliente vuelve a tener sus intentos.
    """
    if ia_caida():
        ping = getattr(get_model_gateway(settings), "ping", None)
        if ping is None or not await ping():
            return 0  # sigue caída: la cola espera entera
        intentos.clear()
    await asegurar_cargado(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            """
            SELECT tenant_id, conversation_id, ultimo FROM (
                SELECT tenant_id,
                       conversation_id,
                       MAX(id) AS ultimo,
                       MIN(created_at) AS primero,
                       ROW_NUMBER() OVER (
                           PARTITION BY tenant_id ORDER BY MIN(created_at)
                       ) AS rn
                FROM inbox_messages
                WHERE status = 'pending'
                GROUP BY tenant_id, conversation_id
                HAVING MAX(created_at) < now() - interval '45 seconds'
                   AND MAX(received_at) > now() - interval '23 hours'
            ) sub
            WHERE rn <= 20
            ORDER BY primero
            LIMIT 200
            """
        )
        filas = await cur.fetchall()
    fila = la_fila(settings.turnos_a_la_vez, settings.turnos_por_negocio)
    tareas = []
    marcas = []
    vistos = set()
    for r in filas:
        tenant, conv = str(r["tenant_id"]), int(str(r["conversation_id"]))
        marca = (tenant, int(str(r["ultimo"])))
        vistos.add(marca)
        if fila.ocupada((tenant, conv)) or intentos.get(marca, 0) >= MAX_RESCATES:
            continue
        intentos[marca] = intentos.get(marca, 0) + 1
        marcas.append(marca)
        tareas.append(process_webhook_turn(tenant_id=tenant, conversation_db_id=conv))
    for vieja in set(intentos) - vistos:
        del intentos[vieja]
    if tareas:
        logger.warning("mensajes_rescatados", conversaciones=len(tareas))
        for marca, resultado in zip(marcas, await asyncio.gather(*tareas), strict=True):
            if resultado and resultado.get("ia_caida"):
                intentos.pop(marca, None)  # no fue culpa del mensaje
    return len(tareas)


async def recover_pending_inbox_conversations(
    settings: Settings | None = None,
    *,
    tenant_id: str | None = None,
    gateway: ModelGateway | None = None,
    arm: OrderSystem | None = None,
    adapter: ChannelAdapter | None = None,
) -> int:
    """Recupera conversaciones con mensajes `pending` tras un reinicio del servicio."""
    cfg = settings or get_settings()
    pending: list[tuple[str, int]] = []
    async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
        if tenant_id is not None:
            await cur.execute(
                """
                SELECT DISTINCT tenant_id, conversation_id
                FROM inbox_messages
                WHERE status = 'pending' AND tenant_id = %s
                ORDER BY conversation_id ASC
                """,
                (tenant_id,),
            )
        else:
            await cur.execute(
                """
                SELECT DISTINCT tenant_id, conversation_id
                FROM inbox_messages
                WHERE status = 'pending'
                ORDER BY tenant_id ASC, conversation_id ASC
                """
            )
        rows = await cur.fetchall()
        pending = [(str(r["tenant_id"]), int(str(r["conversation_id"]))) for r in rows]

    recovered = 0
    for t_id, conv_id in pending:
        res = await process_conversation_turn(
            settings=cfg,
            tenant_id=t_id,
            conversation_db_id=conv_id,
            gateway=gateway,
            arm=arm,
            adapter=adapter,
        )
        if res.get("status") in {"processed", "handoff_silenced"}:
            recovered += 1
    return recovered
