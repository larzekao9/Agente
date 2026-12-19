"""Capa 1/7: Procesadores de bandeja de entrada (agrupación) y bandeja de salida (ventana 24 h)."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx
import structlog

from nova.channel import repository
from nova.channel.delivery import record_failure
from nova.channel.models import (
    ChannelAdapter,
    ChannelSendError,
    InteractiveButton,
    InteractiveListSection,
)
from nova.infra.storage import MediaValidationError, StorageBackend, download_and_store_media
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from nova.security.handoff import is_conversation_in_handoff, maybe_release_stale_handoff
from nova.security.window_policy import decide_delivery_mode, is_window_closed_error

BatchReplyHandler = Callable[[int, list[dict[str, Any]]], Awaitable[dict[str, Any] | None]]

logger = structlog.get_logger(__name__)


async def default_phase1_echo_handler(
    conversation_db_id: int,
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Manejador simple de Fase 1 (se reemplaza por el grafo LangGraph en Fase 2)."""
    parts = [str(m["text_body"]).strip() for m in messages if m.get("text_body")]
    joined = " ".join(parts) if parts else "(mensaje sin texto)"
    return {
        "delivery_mode": "text",
        "payload": {"text": f"Recibimos tu mensaje: {joined}"},
        "fallback_template_name": "nova_seguimiento_general",
        "fallback_template_params": [joined[:100]],
    }


async def process_conversation_inbox(
    conn: repository.AsyncConn,
    *,
    tenant_id: str,
    conversation_db_id: int,
    handler: BatchReplyHandler = default_phase1_echo_handler,
    storage: StorageBackend | None = None,
    media_api_key: str | None = None,
    media_http_client: httpx.AsyncClient | None = None,
    claimed_ids: list[int] | None = None,
) -> int | None:
    """Agrupa mensajes pendientes de una conversación, descarga medios y encola respuesta.

    Adquiere un bloqueo transaccional por conversación para garantizar un turno a la vez.
    """
    await acquire_conversation_turn_lock(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_db_id,
        wait=True,
    )
    batch = await repository.fetch_pending_inbox_batch(
        conn,
        tenant_id=tenant_id,
        conversation_db_id=conversation_db_id,
        claimed_ids=claimed_ids,
    )
    if claimed_ids is not None and {int(row["id"]) for row in batch} != set(claimed_ids):
        raise RuntimeError("Claimed inbox batch changed")
    if not batch:
        return None

    # Fase 3 (§3.2 Opción A): si pasaron >= 15 min sin que nadie tomara el handoff, reactivar.
    await maybe_release_stale_handoff(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_db_id,
    )

    # RF-14: si la conversación ya está en handoff humano, Nova guarda silencio total
    if await is_conversation_in_handoff(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_db_id,
    ):
        await repository.mark_inbox_processed(
            conn,
            tenant_id=tenant_id,
            message_ids=[int(m["id"]) for m in batch],
            batch_id="handoff_silenced",
        )
        return None

    # Descargar adjuntos entrantes a almacenamiento privado si hay storage configurado
    if storage is not None:
        for row in batch:
            attachments = row.get("attachments_json") or []
            if not isinstance(attachments, list):
                continue
            for att in attachments:
                if not isinstance(att, dict) or not att.get("url"):
                    continue
                # Un archivo que no se puede recibir no debe trabar la conversación.
                try:
                    stored = await download_and_store_media(
                        url=str(att["url"]),
                        tenant_id=tenant_id,
                        storage=storage,
                        expected_mime_type=att.get("mime_type"),
                        original_filename=att.get("filename"),
                        api_key=media_api_key,
                        client=media_http_client,
                    )
                except (MediaValidationError, httpx.HTTPError) as exc:
                    logger.warning("inbound_media_rejected", error=str(exc)[:120])
                    row["failed_media"] = True
                    continue
                await repository.save_media_record(
                    conn,
                    tenant_id=tenant_id,
                    inbox_message_id=int(row["id"]),
                    stored=stored,
                )
                if att.get("kind") == "image":
                    row.setdefault("stored_image_keys", []).append(stored.storage_key)
                elif att.get("kind") == "audio":
                    row.setdefault("stored_audio_keys", []).append(stored.storage_key)

    batch_id = f"batch_{uuid.uuid4().hex[:12]}"
    reply = await handler(conversation_db_id, batch)

    outbox_id: int | None = None
    if reply is not None:
        # Clave determinista basada en los IDs del lote para evitar respuestas duplicadas
        msg_ids_key = "-".join(str(m["id"]) for m in batch)
        outbox_id = await repository.enqueue_outbox_message(
            conn,
            tenant_id=tenant_id,
            conversation_db_id=conversation_db_id,
            idempotency_key=f"reply:{conversation_db_id}:{msg_ids_key}",
            delivery_mode=str(reply.get("delivery_mode", "text")),
            payload=dict(reply.get("payload", {})),
            fallback_template_name=reply.get("fallback_template_name"),
            fallback_template_params=reply.get("fallback_template_params"),
        )

    await repository.mark_inbox_processed(
        conn,
        tenant_id=tenant_id,
        message_ids=[int(m["id"]) for m in batch],
        batch_id=batch_id,
    )
    return outbox_id


async def dispatch_outbox_batch(
    conn: repository.AsyncConn,
    *,
    tenant_id: str,
    adapter: ChannelAdapter,
    now: datetime | None = None,
    limit: int = 20,
    only_ids: list[int] | None = None,
    skip_simulated: bool = False,
    commit_each: bool = False,
) -> list[dict[str, Any]]:
    """Envía mensajes pendientes de outbox aplicando política de ventana 24 h y fallback 131047.

    Cada mensaje pasa a `sending` antes de llamar al proveedor. Con `commit_each` (worker de
    salida y envío tras el turno) eso se confirma antes de enviar: si el proceso cae a mitad,
    el mensaje queda dudoso y no se reenvía solo (Agente #9). Solo sale un mensaje si no hay
    otro anterior de su conversación pendiente o en envío; por eso se vuelve a buscar tras
    cada vuelta, hasta `limit`.
    """
    results: list[dict[str, Any]] = []
    waiting: set[int] = set()
    seen: set[int] = set()
    while len(results) < limit:
        rows = await repository.fetch_pending_outbox(
            conn,
            tenant_id=tenant_id,
            limit=limit - len(results),
            only_ids=only_ids,
            skip_simulated=skip_simulated,
        )
        rows = [
            r for r in rows if int(r["id"]) not in seen and int(r["conversation_id"]) not in waiting
        ]
        if not rows:
            break
        progressed = False
        for row in rows:
            if int(row["conversation_id"]) in waiting:
                continue
            outbox_id = int(row["id"])
            seen.add(outbox_id)
            recipient = str(
                row["phone_number"]
                or row["business_scoped_user_id"]
                or row["external_conversation_id"]
            )
            delivery_mode = str(row["delivery_mode"])
            payload: dict[str, Any] = dict(row["payload_json"] or {})
            fallback_name: str | None = row.get("fallback_template_name")
            fallback_params: list[str] | None = row.get("fallback_template_params")
            last_inbound_at: datetime | None = row.get("last_inbound_at")

            decision = decide_delivery_mode(last_inbound_at, now=now)

            if not await repository.mark_outbox_sending(
                conn, tenant_id=tenant_id, outbox_id=outbox_id
            ):
                continue
            if commit_each:
                await conn.commit()
            try:
                if delivery_mode == "template":
                    ext_id = await adapter.send_template(
                        recipient=recipient,
                        template_name=str(payload["template_name"]),
                        language_code=str(payload.get("language_code", "es")),
                        body_params=payload.get("body_params"),
                    )
                elif decision.use_template:
                    if not fallback_name:
                        raise ChannelSendError(
                            f"Ventana de 24 h cerrada ({decision.reason}) "
                            "y sin plantilla de respaldo",
                            error_code="131047",
                        )
                    ext_id = await adapter.send_template(
                        recipient=recipient,
                        template_name=fallback_name,
                        body_params=fallback_params,
                    )
                else:
                    try:
                        ext_id = await _send_in_window(adapter, recipient, delivery_mode, payload)
                    except ChannelSendError as exc:
                        if is_window_closed_error(exc.error_code, str(exc)) and fallback_name:
                            ext_id = await adapter.send_template(
                                recipient=recipient,
                                template_name=fallback_name,
                                body_params=fallback_params,
                            )
                        else:
                            raise

                await repository.mark_outbox_sent(
                    conn,
                    tenant_id=tenant_id,
                    outbox_id=outbox_id,
                    external_message_id=ext_id,
                )
                results.append({"outbox_id": outbox_id, "status": "sent", "external_id": ext_id})
                progressed = True

            except Exception as exc:
                outcome = await record_failure(
                    conn,
                    tenant_id=tenant_id,
                    outbox_id=outbox_id,
                    attempts=int(row.get("attempts") or 0),
                    error=exc,
                )
                results.append({"outbox_id": outbox_id, "status": outcome, "error": str(exc)})
                if outcome == "retry":
                    # Lo que sigue de esta conversación espera, para no salir desordenado.
                    waiting.add(int(row["conversation_id"]))
            if commit_each:
                await conn.commit()

        if not progressed:
            break

    return results


async def _send_in_window(
    adapter: ChannelAdapter,
    recipient: str,
    delivery_mode: str,
    payload: dict[str, Any],
) -> str:
    if delivery_mode == "buttons":
        raw_buttons = payload.get("buttons") or []
        buttons = [InteractiveButton.model_validate(b) for b in raw_buttons]
        return await adapter.send_buttons(
            recipient=recipient,
            body_text=str(payload.get("body_text", "")),
            buttons=buttons,
        )
    if delivery_mode == "list" and hasattr(adapter, "send_list"):
        raw_sections = payload.get("sections") or []
        sections = [InteractiveListSection.model_validate(s) for s in raw_sections]
        send_list_fn = getattr(adapter, "send_list")  # noqa: B009
        return str(
            await send_list_fn(
                recipient=recipient,
                body_text=str(payload.get("body_text", "")),
                button_text=str(payload.get("button_text", "Ver opciones")),
                sections=sections,
            )
        )
    if delivery_mode == "image" and hasattr(adapter, "send_image"):
        send_image_fn = getattr(adapter, "send_image")  # noqa: B009
        return str(
            await send_image_fn(
                recipient=recipient,
                image_url=payload.get("image_url"),
                image_base64=payload.get("image_base64"),
                mime_type=str(payload.get("mime_type") or "image/png"),
                caption=payload.get("caption") or payload.get("text"),
            )
        )
    return await adapter.send_text(
        recipient=recipient,
        text=str(payload.get("text", "")),
    )
