"""API firmada para la bandeja de conversaciones del ARM (`/arm/bandeja/*`, G-B3).

Reglas:
- Toda llamada se firma con HMAC-SHA256 sobre `"<timestamp>.<MÉTODO> <ruta con query>\\n<cuerpo>"`
  usando `ARM_EVENTS_SECRET` (D8) y ventana de 5 minutos.
- Tenant obligatorio en `X-Tenant-Id` y verificado contra cada conversación.
- Lo que escribe la persona sale por `outbox_messages` con `author_role="human"` y respeta la
  ventana de 24 h (409 `ventana_cerrada` si está vencida, D6).
- Una conversación tomada no la contesta el agente ni se libera sola (D7).
"""

import json
import mimetypes
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from nova.channel import repository
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.tenants import settings_for_tenant
from nova.config import get_settings
from nova.execution.commerce_flow import build_resource_id
from nova.infra.db import get_db_connection
from nova.infra.storage import get_storage_backend
from nova.memory.long_term import olvidar_conversacion
from nova.security.arm_events_auth import verify_arm_inbox_signature
from nova.security.handoff import mark_handoff_taken, resume_conversation_from_handoff
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/arm/bandeja", tags=["arm-bandeja"])


class AccionUsuarioBody(BaseModel):
    usuario: str = Field(..., min_length=1, max_length=120)


class ResponderBody(BaseModel):
    texto: str = Field(..., min_length=1, max_length=4000)
    usuario: str = Field(..., min_length=1, max_length=120)
    idempotencia: str = Field(..., min_length=1, max_length=120)


def _ventana_abierta(last_inbound_at: datetime | None, now: datetime | None = None) -> bool:
    if last_inbound_at is None:
        return False
    ref = now or datetime.now(UTC)
    dt = last_inbound_at if last_inbound_at.tzinfo else last_inbound_at.replace(tzinfo=UTC)
    return (ref - dt) <= timedelta(hours=24)


async def _verificar_peticion(request: Request) -> tuple[str, bytes]:
    settings = get_settings()
    raw_body = await request.body()
    tenant_id = (request.headers.get("X-Tenant-Id") or "").strip()
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Falta cabecera X-Tenant-Id"
        )
    path_with_query = request.url.path
    if request.url.query:
        path_with_query = f"{path_with_query}?{request.url.query}"
    ok = verify_arm_inbox_signature(
        request.method,
        path_with_query,
        raw_body,
        tenant_id=tenant_id,
        signature=request.headers.get("X-Arm-Signature"),
        timestamp=request.headers.get("X-Arm-Timestamp"),
        secret=settings.arm_events_secret.get_secret_value(),
        tolerance_seconds=settings.arm_events_tolerance_seconds,
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Firma inválida")
    return tenant_id, raw_body


async def _despachar_outbox(tenant_id: str) -> None:
    settings = get_settings()
    if not settings.kapso_api_key.get_secret_value():
        return
    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await dispatch_outbox_batch(
                conn,
                tenant_id=tenant_id,
                adapter=KapsoAdapter(settings_for_tenant(settings, tenant_id)),
                skip_simulated=settings.nova_env == "development",
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - queda pendiente en outbox
        logger.warning("bandeja_dispatch_failed", error=str(exc)[:200])


def _estado_conversacion(
    status_conv: str,
    tomada_por: str | None,
) -> str:
    if status_conv != "handoff":
        return "agente"
    return "tomada" if tomada_por else "pide_persona"


@router.get("/conversaciones")
async def listar_conversaciones(
    request: Request,
    estado: str = Query(default=""),
    q: str = Query(default=""),
    limite: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    tenant_id, _ = await _verificar_peticion(request)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            """
                SELECT
                    c.id,
                    c.status,
                    c.last_inbound_at,
                    c.updated_at,
                    cu.display_name,
                    cu.phone_number,
                    cu.business_scoped_user_id,
                    (
                        SELECT CASE WHEN a.action = 'handoff_taken' THEN a.actor_username END
                        FROM audit_logs a
                        WHERE a.tenant_id = c.tenant_id
                          AND a.resource_type = 'conversation'
                          AND a.resource_id = c.id::text
                          AND a.action IN (
                              'handoff_to_human', 'handoff_taken',
                              'resume_from_handoff', 'handoff_timeout_resume'
                          )
                        ORDER BY a.created_at DESC, a.id DESC
                        LIMIT 1
                    ) AS tomada_por,
                    (
                        SELECT a.details_json->>'reason' FROM audit_logs a
                        WHERE a.tenant_id = c.tenant_id
                          AND a.action = 'handoff_to_human'
                          AND a.resource_type = 'conversation'
                          AND a.resource_id = c.id::text
                        ORDER BY a.created_at DESC
                        LIMIT 1
                    ) AS motivo,
                    (
                        SELECT COALESCE(body, '[foto]') FROM (
                            SELECT text_body AS body, created_at FROM inbox_messages
                            WHERE tenant_id = c.tenant_id AND conversation_id = c.id
                            UNION ALL
                            SELECT COALESCE(payload_json->>'text', payload_json->>'caption'),
                                   created_at
                            FROM outbox_messages
                            WHERE tenant_id = c.tenant_id AND conversation_id = c.id
                        ) u
                        ORDER BY created_at DESC
                        LIMIT 1
                    ) AS ultimo_texto,
                    (
                        SELECT GREATEST(
                            COALESCE(c.last_inbound_at, c.updated_at),
                            c.updated_at
                        )
                    ) AS ultimo_en
                FROM conversations c
                JOIN customers cu ON cu.id = c.customer_id
                WHERE c.tenant_id = %s
                ORDER BY ultimo_en DESC
                LIMIT %s
                """,
            (tenant_id, limite),
        )
        rows = await cur.fetchall()

    filtro_q = q.strip().lower()
    salida: list[dict[str, Any]] = []
    for r in rows:
        est = _estado_conversacion(str(r["status"]), r.get("tomada_por"))
        if estado and est != estado:
            continue
        res_id = (
            build_resource_id(
                phone_number=r.get("phone_number"),
                business_scoped_user_id=r.get("business_scoped_user_id"),
            )
            or ""
        )
        nombre = str(r.get("display_name") or "").strip() or None
        previa = mask_pii(str(r.get("ultimo_texto") or "")).strip()[:120]
        if filtro_q:
            blob = f"{nombre or ''} {res_id} {previa}".lower()
            if filtro_q not in blob:
                continue
        ultimo_en = r.get("ultimo_en") or r.get("updated_at")
        salida.append(
            {
                "id": str(r["id"]),
                "resourceId": res_id,
                "nombre": nombre,
                "estado": est,
                "tomadaPor": r.get("tomada_por") if est == "tomada" else None,
                "ultimoMensaje": previa,
                "ultimoEn": ultimo_en.isoformat()
                if isinstance(ultimo_en, datetime)
                else str(ultimo_en or ""),
                "ventana24hAbierta": _ventana_abierta(r.get("last_inbound_at")),
                "motivo": r.get("motivo"),
            }
        )
    return {"conversaciones": salida}


@router.get("/conversaciones/{conv_id}/mensajes")
async def obtener_mensajes(
    conv_id: int,
    request: Request,
    antes: str = Query(default=""),
    limite: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    tenant_id, _ = await _verificar_peticion(request)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            """
                SELECT c.id, c.status, c.last_inbound_at, c.updated_at,
                       cu.display_name, cu.phone_number, cu.business_scoped_user_id,
                       (
                        SELECT CASE WHEN a.action = 'handoff_taken' THEN a.actor_username END
                        FROM audit_logs a
                        WHERE a.tenant_id = c.tenant_id
                          AND a.resource_type = 'conversation'
                          AND a.resource_id = c.id::text
                          AND a.action IN (
                              'handoff_to_human', 'handoff_taken',
                              'resume_from_handoff', 'handoff_timeout_resume'
                          )
                        ORDER BY a.created_at DESC, a.id DESC
                        LIMIT 1
                    ) AS tomada_por,
                       (
                           SELECT a.details_json->>'reason' FROM audit_logs a
                           WHERE a.tenant_id = c.tenant_id
                             AND a.action = 'handoff_to_human'
                             AND a.resource_type = 'conversation'
                             AND a.resource_id = c.id::text
                           ORDER BY a.created_at DESC
                           LIMIT 1
                       ) AS motivo
                FROM conversations c
                JOIN customers cu ON cu.id = c.customer_id
                WHERE c.tenant_id = %s AND c.id = %s
                """,
            (tenant_id, conv_id),
        )
        conv = await cur.fetchone()
        if conv is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
            )

        antes_dt = datetime.fromisoformat(antes) if antes else None
        await cur.execute(
            """
                SELECT * FROM (
                    SELECT
                        'in-' || i.id::text AS id,
                        'cliente' AS autor,
                        NULL::text AS autor_nombre,
                        i.message_type AS tipo,
                        COALESCE(
                            NULLIF(trim(i.text_body), ''),
                            CASE i.message_type
                                WHEN 'image' THEN '[foto]'
                                WHEN 'audio' THEN '[audio]'
                                WHEN 'video' THEN '[video]'
                                WHEN 'document' THEN '[archivo]'
                                WHEN 'sticker' THEN '[sticker]'
                                WHEN 'unknown' THEN '[mensaje que no se pudo abrir, '
                                    || 'p. ej. de «ver una vez»]'
                                ELSE ''
                            END
                        ) AS texto,
                        i.created_at AS fecha,
                        i.status AS estado,
                        (
                            SELECT m.storage_key FROM media_files m
                            WHERE m.tenant_id = i.tenant_id AND m.inbox_message_id = i.id
                            ORDER BY m.id DESC LIMIT 1
                        ) AS media_id
                    FROM inbox_messages i
                    WHERE i.tenant_id = %(tenant)s AND i.conversation_id = %(conv)s
                      AND i.message_type <> 'reaction'
                    UNION ALL
                    SELECT
                        'out-' || o.id::text AS id,
                        CASE o.author_role
                            WHEN 'human' THEN 'persona'
                            WHEN 'system' THEN 'sistema'
                            ELSE 'agente'
                        END AS autor,
                        o.author_name AS autor_nombre,
                        o.delivery_mode AS tipo,
                        COALESCE(o.payload_json->>'text', o.payload_json->>'caption', '') AS texto,
                        o.created_at AS fecha,
                        o.status AS estado,
                        NULL::text AS media_id
                    FROM outbox_messages o
                    WHERE o.tenant_id = %(tenant)s AND o.conversation_id = %(conv)s
                ) msgs
                WHERE (%(antes)s::timestamptz IS NULL OR fecha < %(antes)s::timestamptz)
                ORDER BY fecha DESC
                LIMIT %(limite)s
                """,
            {"tenant": tenant_id, "conv": conv_id, "antes": antes_dt, "limite": limite},
        )
        rows = await cur.fetchall()

    est = _estado_conversacion(str(conv["status"]), conv.get("tomada_por"))
    mensajes = [
        {
            "id": str(r["id"]),
            "autor": str(r["autor"]),
            "autorNombre": r.get("autor_nombre"),
            "tipo": str(r["tipo"]),
            "texto": str(r.get("texto") or ""),
            "fecha": r["fecha"].isoformat()
            if isinstance(r["fecha"], datetime)
            else str(r["fecha"]),
            "estado": str(r.get("estado") or ""),
            "mediaId": r.get("media_id"),
        }
        for r in reversed(rows)
    ]
    return {
        "conversacion": {
            "id": str(conv["id"]),
            "resourceId": build_resource_id(
                phone_number=conv.get("phone_number"),
                business_scoped_user_id=conv.get("business_scoped_user_id"),
            )
            or "",
            "nombre": str(conv.get("display_name") or "").strip() or None,
            "estado": est,
            "tomadaPor": conv.get("tomada_por") if est == "tomada" else None,
            "ventana24hAbierta": _ventana_abierta(conv.get("last_inbound_at")),
            "motivo": conv.get("motivo"),
        },
        "mensajes": mensajes,
    }


@router.get("/media/{media_id:path}")
async def obtener_media(media_id: str, request: Request) -> Response:
    tenant_id, _ = await _verificar_peticion(request)
    if ".." in media_id or media_id.startswith("/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="media_id inválido")
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT mime_type FROM media_files WHERE tenant_id = %s AND storage_key = %s LIMIT 1",
            (tenant_id, media_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Archivo no encontrado")
    try:
        data = get_storage_backend(settings).read_bytes(media_id)
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Archivo no disponible"
        ) from exc
    mime = str(
        row.get("mime_type") or mimetypes.guess_type(media_id)[0] or "application/octet-stream"
    )
    return Response(content=data, media_type=mime)


@router.post("/conversaciones/{conv_id}/tomar")
async def tomar_conversacion(conv_id: int, request: Request) -> dict[str, Any]:
    tenant_id, raw_body = await _verificar_peticion(request)
    body = AccionUsuarioBody.model_validate(json.loads(raw_body.decode("utf-8") or "{}"))
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conv_id),
            )
            if await cur.fetchone() is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
                )
        await mark_handoff_taken(
            conn,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            actor_username=body.usuario.strip(),
            actor_role="supervisor",
        )
        await conn.commit()
    return {"ok": True, "estado": "tomada", "tomadaPor": body.usuario.strip()}


@router.post("/conversaciones/{conv_id}/devolver")
async def devolver_conversacion(conv_id: int, request: Request) -> dict[str, Any]:
    tenant_id, raw_body = await _verificar_peticion(request)
    body = AccionUsuarioBody.model_validate(json.loads(raw_body.decode("utf-8") or "{}"))
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conv_id),
            )
            if await cur.fetchone() is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
                )
        await resume_conversation_from_handoff(
            conn,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            actor_username=body.usuario.strip(),
            actor_role="supervisor",
        )
        await conn.commit()
    return {"ok": True, "estado": "agente"}


@router.post("/conversaciones/{conv_id}/olvidar")
async def olvidar_conversacion_cliente(conv_id: int, request: Request) -> dict[str, Any]:
    """Una persona borra la memoria del cliente: el agente lo atiende de cero (mensajes quedan)."""
    tenant_id, raw_body = await _verificar_peticion(request)
    body = AccionUsuarioBody.model_validate(json.loads(raw_body.decode("utf-8") or "{}"))
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        borrados = await olvidar_conversacion(
            conn, tenant_id=tenant_id, conversation_id=conv_id, usuario=body.usuario.strip()
        )
        if not borrados.get("olvidado"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
            )
        await conn.commit()
    return {"ok": True, **borrados}


@router.post("/conversaciones/{conv_id}/responder")
async def responder_conversacion(
    conv_id: int, request: Request, background: BackgroundTasks
) -> dict[str, Any]:
    tenant_id, raw_body = await _verificar_peticion(request)
    body = ResponderBody.model_validate(json.loads(raw_body.decode("utf-8") or "{}"))
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, status, last_inbound_at
                FROM conversations
                WHERE tenant_id = %s AND id = %s
                """,
                (tenant_id, conv_id),
            )
            conv = await cur.fetchone()
            if conv is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
                )
            if not _ventana_abierta(conv.get("last_inbound_at")):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="ventana_cerrada")

        # D7: si aún no está tomada, se toma automáticamente al responder una persona.
        await mark_handoff_taken(
            conn,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            actor_username=body.usuario.strip(),
            actor_role="supervisor",
        )
        outbox_id = await repository.enqueue_outbox_message(
            conn,
            tenant_id=tenant_id,
            conversation_db_id=conv_id,
            idempotency_key=f"human:{body.idempotencia}",
            delivery_mode="text",
            payload={"text": body.texto.strip()},
            author_role="human",
            author_name=body.usuario.strip(),
        )
        await conn.commit()

    background.add_task(_despachar_outbox, tenant_id)
    return {"ok": True, "outboxId": outbox_id, "estado": "tomada"}
