"""Router completo del simulador (/sim, Fases 1 a 5)."""

import asyncio
import base64
import json
import re
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, SecretStr

from nova.arm.cache import CachedArmOrderSystem
from nova.arm.client import ArmOrderSystem
from nova.arm.identidad import build_resource_id
from nova.channel import repository as channel_repo
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.models import (
    InteractiveButton,
    InteractiveListSection,
)
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ModelGateway
from nova.orchestration.turn_service import process_conversation_turn
from nova.security.handoff import (
    escalate_conversation_to_human,
    resume_conversation_from_handoff,
)
from nova.security.webhook_auth import compute_kapso_signature
from nova.sim import arm_dev
from nova.sim import repository as sim_repo
from nova.sim import session as sim_session
from nova.sim.broker import sim_broker
from nova.sim.comprobante_html import COMPROBANTE_HTML
from nova.sim.media import (
    STICKER_GALLERY,
    SimMediaStore,
    SimMediaValidationError,
    get_builtin_sticker_bytes,
)
from nova.sim.scenarios import execute_scenario, load_scenarios
from nova.sim.ui_html import SIM_FULL_HTML

logger = structlog.get_logger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver", "test"}


def _only_from_this_machine(request: Request) -> None:
    """El simulador lee y borra chats: un túnel o un dominio público no deben alcanzarlo."""
    host = request.url.hostname or ""
    # «.test» e «.internal» no existen en internet: son los nombres internos del propio simulador.
    if host not in _LOCAL_HOSTS and not host.endswith((".test", ".internal")):
        raise HTTPException(status_code=404)


router = APIRouter(
    prefix="/sim", tags=["simulator"], dependencies=[Depends(_only_from_this_machine)]
)

# Estado efímero de simulación por chat_id (ej. forzar rechazo 131047 en API falsa)
_force_131047_chats: set[str] = set()


def _get_media_store(request: Request) -> SimMediaStore:
    store: SimMediaStore | None = getattr(request.app.state, "sim_media_store", None)
    if store is None:
        store = SimMediaStore()
        request.app.state.sim_media_store = store
    return store


class SimSendRequest(BaseModel):
    """Solicitud versátil desde el simulador para cualquier tipo de mensaje de WhatsApp."""

    chat_id: str = Field(default="sim_default", min_length=1, max_length=128)
    phone_number: str | None = "+51999000111"
    business_scoped_user_id: str | None = None
    display_name: str = "Cliente Simulado"
    message_type: Literal[
        "text",
        "interactive",
        "image",
        "audio",
        "document",
        "sticker",
        "reaction",
        "location",
        "contacts",
    ] = "text"
    text: str | None = Field(default=None, max_length=4096)
    button_reply_id: str | None = None
    list_reply_id: str | None = None
    reply_to_id: str | None = None
    media_id: str | None = None
    sticker_id: str | None = None
    transcription: str | None = None
    reaction_emoji: str | None = None
    reaction_target_id: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    location_name: str | None = None
    location_address: str | None = None
    contact_name: str | None = None
    contact_phone: str | None = None
    idempotency_key: str | None = None
    sequence_number: int | None = None
    simulate_invalid_signature: bool = False
    enqueue_only: bool = False


class SimBurstRequest(BaseModel):
    """Envía varios mensajes en ráfaga y ejecuta un único turno agrupado."""

    chat_id: str = Field(default="sim_default", min_length=1, max_length=128)
    phone_number: str | None = "+51999000111"
    business_scoped_user_id: str | None = None
    display_name: str = "Cliente Simulado"
    texts: list[str] = Field(..., min_length=1, max_length=10)


class SimWindowRequest(BaseModel):
    """Controla la ventana de 24 h y el rechazo 131047 para un chat simulado."""

    chat_id: str
    hours_ago: float = Field(default=0.0, ge=0.0, le=720.0)
    force_131047: bool = False


class SimInjectOutboundRequest(BaseModel):
    """Inyecta un mensaje saliente interactivo (botones o lista) para probar la UI."""

    chat_id: str
    recipient: str | None = None
    delivery_mode: Literal["buttons", "list", "text"] = "buttons"
    body_text: str = "Selecciona una opción:"
    buttons: list[InteractiveButton] = Field(default_factory=list)
    button_text: str = "Ver opciones"
    sections: list[InteractiveListSection] = Field(default_factory=list)


class SimProactiveOutboxRequest(BaseModel):
    """Encola y despacha un mensaje proactivo por outbox (prueba ventana 24 h y plantillas)."""

    chat_id: str
    text: str = "Recordatorio de tu pedido pendiente"
    fallback_template_name: str = "recordatorio_pago"
    fallback_template_params: list[str] = Field(default_factory=lambda: ["PED-SIM-01"])


class SimHandoffActionRequest(BaseModel):
    """Acciones de la pestaña de agente humano."""

    chat_id: str
    agent_name: str = "Agente Humano"
    text: str = ""
    reason: str = "Intervención manual desde el simulador"


def _extract_outbound_display_text(payload: dict[str, Any]) -> tuple[str, str]:
    msg_type = str(payload.get("type") or "text")
    if msg_type == "text":
        body = (payload.get("text") or {}).get("body") or ""
        return ("text", str(body))
    if msg_type == "interactive":
        inter = payload.get("interactive") or {}
        body = (inter.get("body") or {}).get("text") or ""
        return ("interactive", str(body))
    if msg_type == "image":
        img = payload.get("image") or {}
        caption = str(img.get("caption") or "[Imagen]")
        return ("image", caption)
    if msg_type == "template":
        tpl = payload.get("template") or {}
        tpl_name = str(tpl.get("name") or "plantilla")
        params: list[str] = []
        for comp in tpl.get("components") or []:
            if isinstance(comp, dict) and comp.get("type") == "body":
                for p in comp.get("parameters") or []:
                    if isinstance(p, dict) and p.get("text"):
                        params.append(str(p["text"]))
        suffix = f" — {', '.join(params)}" if params else ""
        return ("template", f"Plantilla: {tpl_name}{suffix}")
    return (msg_type, json.dumps(payload))


def _sim_kapso_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "kapso_api_base_url": "http://sim.internal/sim/kapso",
            "kapso_phone_number_id": settings.kapso_phone_number_id or "sim_phone_001",
            "kapso_api_key": (
                settings.kapso_api_key
                if settings.kapso_api_key.get_secret_value()
                else SecretStr("dev_sim_api_key")
            ),
        }
    )


def _build_kapso_webhook_payload(
    body: SimSendRequest,
    *,
    ext_msg_id: str,
    now_ts: str,
    media_store: SimMediaStore,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Construye el payload fiel a Kapso, el texto para burbuja UI y metadatos UI."""
    contact_obj: dict[str, Any] = {"name": body.display_name}
    if body.phone_number:
        contact_obj["phone_number"] = body.phone_number
    if body.business_scoped_user_id:
        contact_obj["business_scoped_user_id"] = body.business_scoped_user_id

    msg_obj: dict[str, Any] = {
        "id": ext_msg_id,
        "type": body.message_type,
        "timestamp": now_ts,
    }
    if body.sequence_number is not None:
        msg_obj["sequence_number"] = body.sequence_number
    if body.reply_to_id:
        msg_obj["context"] = {"id": body.reply_to_id}

    display_text = body.text or ""
    ui_meta: dict[str, Any] = {}
    if body.reply_to_id:
        ui_meta["reply_to_id"] = body.reply_to_id

    if body.message_type == "text":
        if not body.text:
            raise HTTPException(status_code=400, detail="El mensaje de texto no puede estar vacío")
        msg_obj["text"] = {"body": body.text}

    elif body.message_type == "interactive":
        if body.list_reply_id:
            msg_obj["interactive"] = {
                "type": "list_reply",
                "list_reply": {"id": body.list_reply_id, "title": body.text or body.list_reply_id},
            }
            display_text = body.text or body.list_reply_id
            ui_meta["list_reply_id"] = body.list_reply_id
        else:
            btn_id = body.button_reply_id or "btn_unknown"
            msg_obj["interactive"] = {
                "type": "button_reply",
                "button_reply": {"id": btn_id, "title": body.text or btn_id},
            }
            display_text = body.text or btn_id
            ui_meta["button_reply_id"] = btn_id

    elif body.message_type in ("image", "audio", "document"):
        if not body.media_id:
            raise HTTPException(
                status_code=400, detail=f"Se requiere media_id para {body.message_type}"
            )
        try:
            stored, _ = media_store.load(body.media_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Adjunto media_id no encontrado") from exc

        internal_url = f"http://sim.internal/sim/media/{stored.media_id}"
        browser_url = f"/sim/media/{stored.media_id}"
        kapso_obj: dict[str, Any] = {
            "media_url": internal_url,
            "media_data": {
                "content_type": stored.mime_type,
                "byte_size": stored.size_bytes,
                "filename": stored.filename,
            },
        }
        if body.message_type == "image":
            msg_obj["image"] = {
                "mime_type": stored.mime_type,
                **({"caption": body.text} if body.text else {}),
            }
        elif body.message_type == "document":
            msg_obj["document"] = {
                "mime_type": stored.mime_type,
                "filename": stored.filename,
                **({"caption": body.text} if body.text else {}),
            }
            display_text = body.text or stored.filename
        elif body.message_type == "audio":
            msg_obj["audio"] = {"mime_type": stored.mime_type}
            if body.transcription:
                kapso_obj["transcript"] = {"text": body.transcription, "language": "es"}
                display_text = f"🎤 {body.transcription}"
            else:
                display_text = "🎤 Nota de voz"

        msg_obj["kapso"] = kapso_obj
        ui_meta["media"] = {
            "media_id": stored.media_id,
            "url": browser_url,
            "mime_type": stored.mime_type,
            "filename": stored.filename,
            "size_bytes": stored.size_bytes,
        }

    elif body.message_type == "sticker":
        if body.sticker_id and body.sticker_id in STICKER_GALLERY:
            st_info = STICKER_GALLERY[body.sticker_id]
            msg_obj["kapso"] = {
                "media_url": f"http://sim.internal/sim/stickers/{body.sticker_id}.webp"
            }
            display_text = st_info["label"]
            ui_meta["sticker"] = {
                "sticker_id": body.sticker_id,
                "emoji": st_info["emoji"],
                "label": st_info["label"],
                "url": f"/sim/stickers/{body.sticker_id}.webp",
            }
        elif body.media_id:
            stored, _ = media_store.load(body.media_id)
            msg_obj["kapso"] = {"media_url": f"http://sim.internal/sim/media/{stored.media_id}"}
            display_text = "Sticker"
            ui_meta["sticker"] = {"url": f"/sim/media/{stored.media_id}", "emoji": "🖼️"}
        else:
            raise HTTPException(status_code=400, detail="Sticker requiere sticker_id o media_id")

    elif body.message_type == "reaction":
        msg_obj["reaction"] = {
            "message_id": body.reaction_target_id or "",
            "emoji": body.reaction_emoji or "",
        }
        display_text = body.reaction_emoji or ""

    elif body.message_type == "location":
        lat = body.latitude if body.latitude is not None else -12.1191
        lng = body.longitude if body.longitude is not None else -77.0349
        loc_name = body.location_name or "Ubicación compartida"
        loc_addr = body.location_address or "Miraflores, Lima"
        msg_obj["location"] = {
            "latitude": lat,
            "longitude": lng,
            "name": loc_name,
            "address": loc_addr,
        }
        display_text = f"📍 {loc_name} ({lat:.4f}, {lng:.4f})"
        ui_meta["location"] = msg_obj["location"]

    elif body.message_type == "contacts":
        c_name = body.contact_name or "Juan Pérez"
        c_phone = body.contact_phone or "+51999123456"
        msg_obj["contacts"] = [
            {
                "name": {"formatted_name": c_name},
                "phones": [{"phone": c_phone}],
            }
        ]
        display_text = f"👤 Contacto: {c_name} ({c_phone})"
        ui_meta["contact"] = {"name": c_name, "phone": c_phone}

    webhook_payload = {
        "conversation": {"id": body.chat_id},
        "contact": contact_obj,
        "message": msg_obj,
    }
    return (webhook_payload, display_text, ui_meta)


def _arm_for_tenant(settings: Settings, tenant_id: str) -> ArmOrderSystem | None:
    """Cliente del ARM con la clave del negocio activo; sin clave, el agente trabaja sin ARM."""
    key = sim_session.api_key_for(tenant_id, settings)
    if not key:
        return None
    return CachedArmOrderSystem(settings=settings, api_key=key)


def _flow(chat_id: str, step: str, **extra: Any) -> None:
    """Publica un paso del recorrido del mensaje para el panel «Flujo» de la UI."""
    sim_broker.publish("flow", {"chat_id": chat_id, "step": step, **extra})


async def _drive_conversation_turn(
    *,
    request: Request,
    settings: Settings,
    chat_id: str,
    inbound_sim_id: int | None = None,
) -> dict[str, Any]:
    """Ejecuta inbox -> cerebro -> handoff/trazas -> outbox -> KapsoAdapter -> /sim/kapso."""
    tenant_id = sim_session.active_tenant(settings)
    custom_gateway: ModelGateway | None = getattr(request.app.state, "sim_model_gateway", None)

    sim_broker.publish("typing", {"chat_id": chat_id, "typing": True})
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request.app),
            base_url="http://sim.internal",
        ) as internal_http:
            adapter = KapsoAdapter(_sim_kapso_settings(settings), client=internal_http)
            result = await process_conversation_turn(
                settings=settings,
                tenant_id=tenant_id,
                chat_id=chat_id,
                gateway=custom_gateway,
                arm=getattr(request.app.state, "sim_arm_client", None)
                or _arm_for_tenant(settings, tenant_id),
                use_default_arm=False,
                adapter=adapter,
                media_http_client=internal_http,
                on_step=lambda step, extra: _flow(chat_id, step, **extra),
            )

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail="Conversation not found after webhook")

        async with get_db_connection(settings, register_pgvector=False) as conn:
            if inbound_sim_id is not None:
                updated_in = await sim_repo.update_sim_message_status(
                    conn,
                    tenant_id=tenant_id,
                    message_id=inbound_sim_id,
                    delivery_status="read",
                    trace_id=result.get("trace_id"),
                )
            else:
                updated_in = None

            debug_snap = await sim_repo.get_sim_debug_snapshot(
                conn, tenant_id=tenant_id, chat_id=chat_id
            )
            debug_snap["force_131047"] = chat_id in _force_131047_chats
            await conn.commit()

        if updated_in is not None:
            sim_broker.publish("status", updated_in)
        sim_broker.publish("debug", debug_snap)
        _flow(chat_id, "done", status=result.get("status"))

        if result.get("status") == "handoff_silenced":
            return {
                "status": "handoff_silenced",
                "chat_id": chat_id,
                "trace_id": None,
                "outbox": [],
            }
    except Exception:
        _flow(chat_id, "error")
        raise
    finally:
        sim_broker.publish("typing", {"chat_id": chat_id, "typing": False})

    return {
        "status": "processed",
        "chat_id": chat_id,
        "trace_id": result.get("trace_id"),
        "route": result.get("route"),
        "model_used": result.get("model_used"),
        "handoff_requested": bool(result.get("handoff_requested", False)),
        "outbox": result.get("outbox") or [],
    }


@router.get("", response_class=HTMLResponse)
async def sim_chat_page() -> str:
    """Sirve la interfaz web completa del simulador tipo WhatsApp."""
    return SIM_FULL_HTML


class SimSessionRequest(BaseModel):
    """Negocio del ARM y teléfono del cliente con los que se abre el chat."""

    tenant_id: str = Field(min_length=1, max_length=100)
    phone_number: str = Field(min_length=1, max_length=32)


def _session_payload(session: sim_session.SimSession) -> dict[str, str]:
    return {
        "tenant_id": session.tenant_id,
        "tenant_name": session.tenant_name,
        "phone_number": session.phone_number,
        "chat_id": session.chat_id,
    }


@router.get("/negocios")
async def sim_list_negocios() -> dict[str, Any]:
    """Negocios disponibles en el ARM (para el selector de la pantalla de entrada)."""
    try:
        negocios = await arm_dev.list_negocios(get_settings())
    except arm_dev.ArmDevError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"negocios": negocios}


@router.get("/session")
async def sim_get_session() -> dict[str, Any]:
    """Sesión actual del simulador (negocio y teléfono), o null si aún no se entró al chat."""
    session = sim_session.get_session()
    return {"session": _session_payload(session) if session else None}


@router.post("/session")
async def sim_start_session(body: SimSessionRequest) -> dict[str, Any]:
    """Entra al chat: valida el teléfono, pide al ARM una clave para el negocio y fija la sesión."""
    settings = get_settings()
    try:
        phone = sim_session.normalize_phone(body.phone_number)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    if not sim_session.is_valid_tenant_id(body.tenant_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Negocio inválido"
        )
    try:
        cred = await arm_dev.issue_credential(settings, body.tenant_id)
    except arm_dev.ArmDevError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    session = sim_session.SimSession(
        tenant_id=cred["tenantId"], tenant_name=cred["nombre"], phone_number=phone
    )
    # La base de Nova exige que el negocio exista en `tenants` (clave foránea de todas las tablas).
    async with get_db_connection(settings, register_pgvector=False) as conn:
        await sim_repo.ensure_tenant(conn, tenant_id=session.tenant_id, name=session.tenant_name)
        await conn.commit()
    sim_session.set_session(session, cred["clave"])
    return {"session": _session_payload(session)}


@router.delete("/session")
async def sim_end_session() -> dict[str, Any]:
    """Sale del chat para elegir otro negocio o teléfono."""
    sim_session.clear_session()
    return {"session": None}


@router.get("/chats")
async def get_sim_chats() -> dict[str, Any]:
    """Lista todos los hilos de clientes simulados."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        chats = await sim_repo.list_sim_chats(conn, tenant_id=sim_session.active_tenant(settings))
    return {"chats": chats}


@router.get("/messages")
async def get_sim_messages(
    chat_id: str = Query(default="sim_default"),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    """Devuelve el historial cronológico de un chat simulado."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        items = await sim_repo.list_sim_messages(
            conn,
            tenant_id=sim_session.active_tenant(settings),
            chat_id=chat_id,
            limit=limit,
        )
    return {"chat_id": chat_id, "messages": items}


@router.delete("/messages/{message_id}")
async def delete_sim_message(message_id: int) -> dict[str, Any]:
    """Marca un mensaje como 'Se eliminó este mensaje' y notifica por SSE."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        deleted = await sim_repo.soft_delete_sim_message(
            conn,
            tenant_id=sim_session.active_tenant(settings),
            message_id=message_id,
        )
        await conn.commit()
    if deleted is None:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    sim_broker.publish("status", deleted)
    return {"deleted": deleted}


@router.post("/chats/{chat_id}/reset")
async def reset_sim_chat(chat_id: str) -> dict[str, Any]:
    """Borra toda la memoria, estado y mensajes de la conversación (cliente nuevo de cero)."""
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        result = await sim_repo.reset_sim_chat_memory(
            conn,
            tenant_id=tenant_id,
            chat_id=chat_id,
        )
        await conn.commit()
    _force_131047_chats.discard(chat_id)
    sim_broker.publish("reset", {"chat_id": chat_id})
    return {"status": "reset", **result}


@router.get("/debug")
async def get_sim_debug(chat_id: str = Query(default="sim_default")) -> dict[str, Any]:
    """Devuelve el estado interno de la conversación, ventana de 24 h y última traza."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        snap = await sim_repo.get_sim_debug_snapshot(
            conn,
            tenant_id=sim_session.active_tenant(settings),
            chat_id=chat_id,
        )
    snap["force_131047"] = chat_id in _force_131047_chats
    return snap


async def flush_sim_notices(app: Any) -> int:
    """Entrega en el chat los avisos del ARM (pago aprobado, en camino…) como lo haría Kapso."""
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        pending = await sim_repo.pending_sim_notices(conn, tenant_id=tenant_id)
        if not pending:
            return 0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sim.internal"
        ) as internal_http:
            adapter = KapsoAdapter(_sim_kapso_settings(settings), client=internal_http)
            results = await dispatch_outbox_batch(
                conn, tenant_id=tenant_id, adapter=adapter, only_ids=pending
            )
        await conn.commit()
    sim_broker.publish("flow", {"chat_id": None, "step": "aviso"})
    return len(results)


async def _notice_loop(app: Any) -> None:
    while True:
        try:
            await flush_sim_notices(app)
        except Exception as exc:  # noqa: BLE001 - se reintenta en la siguiente vuelta
            logger.warning("sim_notice_flush_failed", error=str(exc))
        await asyncio.sleep(2)


@router.get("/turns")
async def get_sim_turns(chat_id: str = Query(default="sim_default")) -> dict[str, Any]:
    """Recorrido real de cada turno del chat, tal como quedó guardado."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        items = await sim_repo.list_sim_turns(
            conn, tenant_id=sim_session.active_tenant(settings), chat_id=chat_id
        )
    return {"chat_id": chat_id, "items": items}


@router.get("/stream")
async def sim_sse_stream(request: Request) -> StreamingResponse:
    """Flujo SSE en tiempo real hacia el navegador."""

    async def _frames() -> AsyncIterator[str]:
        notices = asyncio.create_task(_notice_loop(request.app))
        try:
            async for frame in sim_broker.subscribe():
                yield frame
        finally:
            notices.cancel()

    return StreamingResponse(
        _frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/stickers")
async def list_stickers() -> dict[str, Any]:
    """Devuelve la galería integrada de stickers WebP."""
    return {"stickers": list(STICKER_GALLERY.values())}


@router.get("/stickers/{sticker_id}.webp")
async def serve_builtin_sticker(sticker_id: str) -> Response:
    """Sirve bytes WebP válidos de un sticker integrado."""
    try:
        content = get_builtin_sticker_bytes(sticker_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Sticker no encontrado") from exc
    return Response(content=content, media_type="image/webp")


@router.post("/media")
async def upload_sim_media(request: Request) -> dict[str, Any]:
    """Recibe un archivo pegado, arrastrado o seleccionado y valida tipo y tamaño (§3.2)."""
    store = _get_media_store(request)
    content_type = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    as_sticker = request.headers.get("X-Sim-Sticker") == "1"

    if content_type == "application/json":
        data = await request.json()
        raw_b64 = str(data.get("content_b64") or "")
        content = base64.b64decode(raw_b64)
        mime_type = str(data.get("mime_type") or "application/octet-stream")
        filename = str(data.get("filename") or "upload.bin")
        as_sticker = bool(data.get("as_sticker", as_sticker))
    else:
        content = await request.body()
        mime_type = content_type or "application/octet-stream"
        raw_name = request.headers.get("X-Filename") or "upload.bin"
        filename = urllib.parse.unquote(raw_name)

    try:
        stored = store.save(
            content=content,
            mime_type=mime_type,
            filename=filename,
            as_sticker=as_sticker,
        )
    except SimMediaValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return {
        **stored.model_dump(),
        "url": f"/sim/media/{stored.media_id}",
    }


@router.get("/media/{media_id}")
async def serve_sim_media(media_id: str, request: Request) -> Response:
    """Sirve un adjunto subido al simulador tanto para el navegador como para Nova."""
    store = _get_media_store(request)
    try:
        meta, content = store.load(media_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Media no encontrado") from exc
    return Response(content=content, media_type=meta.mime_type)


# «QR a nombre de <titular> · Cuenta N.º <número>»: así describe el ARM el cobro por QR.
_QR_DETALLE = re.compile(
    r"a nombre de\s+(?P<titular>.+?)\s*·\s*Cuenta N\.?º?\s*(?P<cuenta>[\d .-]+)"
)


def datos_del_qr(metodos: list[Any], negocio: str) -> tuple[str, str]:
    """Titular y cuenta del cobro por QR del negocio; si no los dice, el nombre del negocio."""
    for m in metodos:
        if str(getattr(m, "tipo", "")) == "qr" and (
            hallado := _QR_DETALLE.search(str(getattr(m, "detalle", "")))
        ):
            return hallado.group("titular").strip(), hallado.group("cuenta").strip()
    return negocio, ""


@router.get("/comprobante", response_class=HTMLResponse)
async def sim_comprobante_page() -> str:
    """Página aparte para armar y descargar un comprobante de PRUEBA (probar por WhatsApp real)."""
    return COMPROBANTE_HTML


@router.get("/comprobante/datos")
async def sim_comprobante_datos(phone: str | None = None) -> dict[str, Any]:
    """Datos para armar un comprobante de PRUEBA: la cuenta del QR del negocio activo y, si el
    cliente tiene un pedido sin pagar, su total como monto sugerido. El monto lo pone quien prueba.
    """
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    arm = _arm_for_tenant(settings, tenant_id)
    if arm is None:
        raise HTTPException(status_code=409, detail="El negocio activo no tiene el ARM conectado")
    info = await arm.get_business_info(tenant_id=tenant_id)
    titular, cuenta = datos_del_qr(list(info.metodosPago), info.nombre)
    sugerido: dict[str, Any] | None = None
    if phone:
        try:
            resource_id = build_resource_id(
                phone_number=sim_session.normalize_phone(phone), business_scoped_user_id=None
            )
            pedidos = await arm.get_customer_order(tenant_id=tenant_id, resource_id=resource_id)
        except Exception:  # sin pedidos a mano, el monto lo escribe quien prueba
            pedidos = []
        por_pagar = [
            p
            for p in pedidos
            if str(getattr(p.pagoEstado, "value", p.pagoEstado)) in ("pendiente", "rechazado")
            and str(getattr(p.pedidoEstado, "value", p.pedidoEstado)) == "creado"
        ]
        if por_pagar:
            ultimo = por_pagar[-1]
            sugerido = {"pedido": ultimo.codigo, "monto": ultimo.total_bs}
    return {
        "negocio": info.nombre,
        "titular": titular,
        "cuenta": cuenta,
        "banco": "Banco Demo del Sur",
        "sugerido": sugerido,
    }


@router.get("/kapso/meta/whatsapp/v24.0/{phone_number_id}/messages")
async def fake_kapso_historial(phone_number_id: str) -> dict[str, Any]:
    """Historial vacío: en local nadie contesta desde la bandeja de Kapso."""
    return {"data": [], "paging": {}}


@router.post("/kapso/meta/whatsapp/v21.0/{phone_number_id}/messages")
async def fake_kapso_messages_api(
    phone_number_id: str,
    request: Request,
) -> Response:
    """API falsa de Kapso: simula ventana de 24 h (131047), guarda mensajes y emite SSE."""
    settings = get_settings()
    expected_key = settings.kapso_api_key.get_secret_value()
    provided_key = request.headers.get("X-API-Key") or ""
    if expected_key and provided_key != expected_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-API-Key in fake Kapso API",
        )

    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be JSON object")

    recipient = str(payload.get("to") or "")
    msg_type, display_text = _extract_outbound_display_text(payload)
    tenant_id = sim_session.active_tenant(settings)

    async with get_db_connection(settings, register_pgvector=False) as conn:
        chat_id, cust_phone, cust_bsuid, cust_name = await sim_repo.resolve_chat_for_recipient(
            conn,
            tenant_id=tenant_id,
            recipient=recipient,
        )

        # Regla de WhatsApp (Fase 4): si la ventana de 24 h está cerrada o se forzó 131047,
        # rechazar cualquier mensaje que NO sea plantilla con el código oficial 131047.
        window_closed = (chat_id in _force_131047_chats) or (
            await sim_repo.is_recipient_window_closed(conn, tenant_id=tenant_id, chat_id=chat_id)
        )
        if window_closed and msg_type != "template":
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "error": {
                        "code": 131047,
                        "message": "Re-engagement message required (24h window closed)",
                    }
                },
            )

        ext_id = f"wamid.sim.out.{uuid.uuid4().hex[:12]}"
        saved = await sim_repo.insert_sim_message(
            conn,
            tenant_id=tenant_id,
            chat_id=chat_id,
            direction="outbound",
            sender_role="nova",
            message_type=msg_type,
            external_message_id=ext_id,
            text_body=display_text,
            payload=payload,
            customer_phone=cust_phone,
            customer_bsuid=cust_bsuid,
            customer_name=cust_name,
            delivery_status="delivered",
        )
        await conn.commit()

    sim_broker.publish("message", saved)
    _ = phone_number_id
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "messaging_product": "whatsapp",
            "contacts": [{"input": recipient, "wa_id": recipient}],
            "messages": [{"id": ext_id}],
        },
    )


@router.post("/send")
async def sim_send_message(body: SimSendRequest, request: Request) -> dict[str, Any]:
    """Firma el payload como Kapso, llama a POST /webhooks/kapso y ejecuta el turno completo."""
    settings = get_settings()
    secret = settings.kapso_webhook_secret.get_secret_value()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="KAPSO_WEBHOOK_SECRET vacío: configúralo en .env para firmar el webhook",
        )

    tenant_id = sim_session.active_tenant(settings)
    ext_msg_id = f"wamid.sim.in.{uuid.uuid4().hex[:12]}"
    idem_key = body.idempotency_key or f"sim_idem_{uuid.uuid4().hex[:12]}"
    now_ts = str(int(datetime.now(UTC).timestamp()))
    media_store = _get_media_store(request)

    webhook_payload, display_text, ui_meta = _build_kapso_webhook_payload(
        body,
        ext_msg_id=ext_msg_id,
        now_ts=now_ts,
        media_store=media_store,
    )
    raw_bytes = json.dumps(webhook_payload).encode("utf-8")
    signature = (
        "0" * 64 if body.simulate_invalid_signature else compute_kapso_signature(raw_bytes, secret)
    )

    # 1. Entregar al webhook real POST /webhooks/kapso
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sim.internal") as asgi_http:
        wh_resp = await asgi_http.post(
            "/webhooks/kapso",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": signature,
                "X-Idempotency-Key": idem_key,
                "X-Sim-Tenant-Id": tenant_id,
                "X-Sim-Defer-Processing": "1",
            },
        )

    if wh_resp.status_code != status.HTTP_200_OK:
        raise HTTPException(status_code=wh_resp.status_code, detail=wh_resp.text)

    wh_data = wh_resp.json()
    if wh_data.get("status") == "duplicate":
        return {
            "status": "duplicate",
            "chat_id": body.chat_id,
            "idempotency_key": idem_key,
            "webhook": wh_data,
        }

    # Un mensaje entrante nuevo del cliente reabre naturalmente la ventana de 24 h
    _force_131047_chats.discard(body.chat_id)

    # Caso especial: reacción con emoji sobre una burbuja existente
    if body.message_type == "reaction" and body.reaction_target_id:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            reacted = await sim_repo.apply_sim_reaction(
                conn,
                tenant_id=tenant_id,
                chat_id=body.chat_id,
                target_external_id=body.reaction_target_id,
                emoji=body.reaction_emoji or "",
            )
            # Limpiar fila de reacción del inbox para que no quede pendiente
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE inbox_messages
                    SET status = 'processed', batch_id = 'reaction_event', processed_at = NOW()
                    WHERE tenant_id = %s AND idempotency_key = %s
                    """,
                    (tenant_id, idem_key),
                )
            await conn.commit()
        if reacted is not None:
            sim_broker.publish("status", reacted)
        return {
            "status": "reaction_applied",
            "chat_id": body.chat_id,
            "idempotency_key": idem_key,
            "webhook": wh_data,
        }

    # 2. Guardar burbuja entrante en sim_messages y empujar por SSE
    stored_payload = {**webhook_payload, "ui_meta": ui_meta}
    async with get_db_connection(settings, register_pgvector=False) as conn:
        inbound_saved = await sim_repo.insert_sim_message(
            conn,
            tenant_id=tenant_id,
            chat_id=body.chat_id,
            direction="inbound",
            sender_role="customer",
            message_type=body.message_type,
            external_message_id=ext_msg_id,
            text_body=display_text,
            payload=stored_payload,
            customer_phone=body.phone_number,
            customer_bsuid=body.business_scoped_user_id,
            customer_name=body.display_name,
            idempotency_key=idem_key,
            delivery_status="delivered",
        )
        await conn.commit()

    sim_broker.publish("message", inbound_saved)

    if body.enqueue_only:
        return {
            "status": "enqueued",
            "chat_id": body.chat_id,
            "idempotency_key": idem_key,
            "sim_message_id": inbound_saved["id"],
            "webhook": wh_data,
        }

    turn_summary = await _drive_conversation_turn(
        request=request,
        settings=settings,
        chat_id=body.chat_id,
        inbound_sim_id=int(inbound_saved["id"]),
    )
    return {
        **turn_summary,
        "idempotency_key": idem_key,
        "webhook": wh_data,
    }


@router.post("/burst")
async def sim_send_burst(body: SimBurstRequest, request: Request) -> dict[str, Any]:
    """Encola N mensajes rápidos en el webhook y los procesa agrupados en 1 solo turno."""
    settings = get_settings()
    enqueued_ids: list[int] = []
    for seq, txt in enumerate(body.texts, start=1):
        res = await sim_send_message(
            SimSendRequest(
                chat_id=body.chat_id,
                phone_number=body.phone_number,
                business_scoped_user_id=body.business_scoped_user_id,
                display_name=body.display_name,
                message_type="text",
                text=txt,
                sequence_number=seq,
                enqueue_only=True,
            ),
            request=request,
        )
        if "sim_message_id" in res:
            enqueued_ids.append(int(res["sim_message_id"]))

    turn_summary = await _drive_conversation_turn(
        request=request,
        settings=settings,
        chat_id=body.chat_id,
        inbound_sim_id=enqueued_ids[-1] if enqueued_ids else None,
    )
    return {
        **turn_summary,
        "burst_count": len(body.texts),
    }


@router.post("/window")
async def sim_set_window(body: SimWindowRequest) -> dict[str, Any]:
    """Ajusta la hora del último mensaje del cliente para abrir/cerrar la ventana de 24 h."""
    settings = get_settings()
    if body.force_131047:
        _force_131047_chats.add(body.chat_id)
    else:
        _force_131047_chats.discard(body.chat_id)

    target_time = datetime.now(UTC) - timedelta(hours=body.hours_ago)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        updated = await sim_repo.set_conversation_last_inbound(
            conn,
            tenant_id=sim_session.active_tenant(settings),
            chat_id=body.chat_id,
            last_inbound_at=target_time,
        )
        snap = await sim_repo.get_sim_debug_snapshot(
            conn,
            tenant_id=sim_session.active_tenant(settings),
            chat_id=body.chat_id,
        )
        await conn.commit()

    snap["force_131047"] = body.chat_id in _force_131047_chats
    sim_broker.publish("debug", snap)

    if updated is None:
        return {
            "chat_id": body.chat_id,
            "window_open": body.hours_ago < 23.9 and not body.force_131047,
            "force_131047": body.force_131047,
            "note": "Conversación aún no creada en BD; el flag force_131047 quedó registrado.",
        }
    return {
        "chat_id": body.chat_id,
        **updated,
        "force_131047": body.force_131047,
    }


@router.post("/inject-outbound")
async def sim_inject_outbound(body: SimInjectOutboundRequest, request: Request) -> dict[str, Any]:
    """Envía botones o listas interactivas mediante KapsoAdapter -> /sim/kapso."""
    settings = get_settings()
    recipient = body.recipient or body.chat_id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=request.app),
        base_url="http://sim.internal",
    ) as internal_http:
        adapter = KapsoAdapter(_sim_kapso_settings(settings), client=internal_http)
        if body.delivery_mode == "buttons":
            buttons = body.buttons or [
                InteractiveButton(id="opt_pago_a", title="Enviar comprobante"),
                InteractiveButton(id="btn_human", title="Hablar con persona"),
            ]
            ext_id = await adapter.send_buttons(recipient, body.body_text, buttons)
        elif body.delivery_mode == "list":
            ext_id = await adapter.send_list(
                recipient,
                body.body_text,
                body.button_text,
                body.sections,
            )
        else:
            ext_id = await adapter.send_text(recipient, body.body_text)
    return {"status": "sent", "external_id": ext_id}


@router.post("/proactive-outbox")
async def sim_proactive_outbox(
    body: SimProactiveOutboxRequest,
    request: Request,
) -> dict[str, Any]:
    """Encola un mensaje saliente en outbox y lo despacha (ejercita ventana 24 h y 131047)."""
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id FROM conversations
                WHERE tenant_id = %s AND external_conversation_id = %s
                """,
                (tenant_id, body.chat_id),
            )
            conv_row = await cur.fetchone()
            if conv_row is None:
                raise HTTPException(
                    status_code=404, detail="Inicia el chat primero antes de enviar outbox"
                )
            conv_db_id = int(str(conv_row["id"]))

        outbox_id = await channel_repo.enqueue_outbox_message(
            conn,
            tenant_id=tenant_id,
            conversation_db_id=conv_db_id,
            idempotency_key=f"sim_proactive_{uuid.uuid4().hex[:12]}",
            delivery_mode="text",
            payload={"text": body.text},
            fallback_template_name=body.fallback_template_name,
            fallback_template_params=body.fallback_template_params,
        )
        await conn.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request.app),
            base_url="http://sim.internal",
        ) as internal_http:
            adapter = KapsoAdapter(_sim_kapso_settings(settings), client=internal_http)
            results = await dispatch_outbox_batch(conn, tenant_id=tenant_id, adapter=adapter)
        await conn.commit()

    return {"outbox_id": outbox_id, "results": results}


@router.post("/handoff/escalate")
async def sim_handoff_escalate(body: SimHandoffActionRequest) -> dict[str, Any]:
    """Pone la conversación en estado handoff (Nova deja de responder)."""
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, customer_id FROM conversations
                WHERE tenant_id = %s AND external_conversation_id = %s
                """,
                (tenant_id, body.chat_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Conversación no encontrada")
            conv_db_id = int(str(row["id"]))
            cust_db_id = int(str(row["customer_id"]))

        await escalate_conversation_to_human(
            conn,
            tenant_id=tenant_id,
            conversation_id=conv_db_id,
            customer_id=cust_db_id,
            reason=body.reason,
            trigger=f"sim_human_tab:{body.agent_name}",
        )
        snap = await sim_repo.get_sim_debug_snapshot(
            conn, tenant_id=tenant_id, chat_id=body.chat_id
        )
        await conn.commit()

    sim_broker.publish("debug", snap)
    return {"chat_id": body.chat_id, "status": "handoff"}


@router.post("/handoff/reply")
async def sim_handoff_reply(body: SimHandoffActionRequest) -> dict[str, Any]:
    """Permite que un agente humano escriba directamente en el mismo hilo del chat (Fase 5)."""
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="El mensaje del agente humano está vacío")

    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    ext_id = f"wamid.sim.human.{uuid.uuid4().hex[:12]}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        _, cust_phone, cust_bsuid, cust_name = await sim_repo.resolve_chat_for_recipient(
            conn, tenant_id=tenant_id, recipient=body.chat_id
        )
        # G-B6: pasa también por outbox_messages (`author_role='human'`) para que quede en el
        # transcript y use el mismo camino que `/arm/bandeja/conversaciones/{id}/responder`.
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM conversations "
                "WHERE tenant_id = %s AND external_conversation_id = %s",
                (tenant_id, body.chat_id),
            )
            conv_row = await cur.fetchone()
        if conv_row is not None:
            conv_id = int(str(conv_row["id"]))
            await channel_repo.enqueue_outbox_message(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conv_id,
                idempotency_key=f"sim-human:{ext_id}",
                delivery_mode="text",
                payload={"text": body.text.strip()},
                author_role="human",
                author_name=body.agent_name,
            )
        saved = await sim_repo.insert_sim_message(
            conn,
            tenant_id=tenant_id,
            chat_id=body.chat_id,
            direction="outbound",
            sender_role="human_agent",
            message_type="text",
            external_message_id=ext_id,
            text_body=body.text.strip(),
            payload={"agent_name": body.agent_name},
            customer_phone=cust_phone,
            customer_bsuid=cust_bsuid,
            customer_name=cust_name,
            delivery_status="delivered",
        )
        await conn.commit()

    sim_broker.publish("message", saved)
    return {"status": "sent", "message": saved}


@router.post("/handoff/resume")
async def sim_handoff_resume(body: SimHandoffActionRequest) -> dict[str, Any]:
    """Devuelve la conversación de handoff a open para que Nova vuelva a responder."""
    settings = get_settings()
    tenant_id = sim_session.active_tenant(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id FROM conversations
                WHERE tenant_id = %s AND external_conversation_id = %s
                """,
                (tenant_id, body.chat_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Conversación no encontrada")
            conv_db_id = int(str(row["id"]))

        await resume_conversation_from_handoff(
            conn,
            tenant_id=tenant_id,
            conversation_id=conv_db_id,
            actor_username=body.agent_name,
            actor_role="supervisor",
        )
        snap = await sim_repo.get_sim_debug_snapshot(
            conn, tenant_id=tenant_id, chat_id=body.chat_id
        )
        await conn.commit()

    sim_broker.publish("debug", snap)
    return {"chat_id": body.chat_id, "status": "open"}


@router.get("/scenarios")
async def get_sim_scenarios() -> dict[str, Any]:
    """Lista los escenarios reproducibles guardados en JSON."""
    return {"scenarios": load_scenarios()}


@router.post("/scenarios/{scenario_id}/run")
async def run_sim_scenario(
    scenario_id: str,
    request: Request,
    chat_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Ejecuta un escenario JSON completo contra la instancia actual."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=request.app),
        base_url="http://sim.internal",
    ) as client:
        try:
            return await execute_scenario(client, scenario_id=scenario_id, chat_id=chat_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
