"""API firmada para la bandeja de conversaciones del ARM (`/arm/bandeja/*`, G-B3).

Reglas:
- Toda llamada se firma con HMAC-SHA256 sobre `"<timestamp>.<MÉTODO> <ruta con query>\\n<cuerpo>"`
  usando `ARM_EVENTS_SECRET` (D8) y ventana de 5 minutos.
- Tenant obligatorio en `X-Tenant-Id` y verificado contra cada conversación.
- Lo que escribe la persona sale por `outbox_messages` con `author_role="human"` y respeta la
  ventana de 24 h (409 `ventana_cerrada` si está vencida, D6).
- Una conversación tomada no la contesta el agente ni se libera sola (D7).
"""

import base64
import mimetypes
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, ValidationError

from nova.arm.identidad import build_resource_id, resolver_resource_id
from nova.channel import repository
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.negocios import registro
from nova.channel.seguimiento import nota_del_lead, proxima_hora, recordar_ahora, silenciar
from nova.channel.tenants import numbers, settings_for_tenant
from nova.config import get_settings, omitir_simulados
from nova.infra.db import get_db_connection, tablas_plataforma
from nova.infra.storage import get_storage_backend
from nova.memory.long_term import olvidar_conversacion
from nova.security.arm_events_auth import verificar_peticion_arm
from nova.security.handoff import mark_handoff_taken, resume_conversation_from_handoff
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/arm/bandeja", tags=["arm-bandeja"])


class AccionUsuarioBody(BaseModel):
    usuario: str = Field(..., min_length=1, max_length=120)


class RecordarBody(BaseModel):
    usuario: str = Field(..., min_length=1, max_length=120)
    accion: Literal["enviar", "silenciar", "reanudar"]
    idempotencia: str = Field(default="", max_length=120)


class ResponderBody(BaseModel):
    texto: str = Field(..., min_length=1, max_length=4000)
    usuario: str = Field(..., min_length=1, max_length=120)
    idempotencia: str = Field(..., min_length=1, max_length=120)


def _leer[T: BaseModel](modelo: type[T], crudo: bytes) -> T:
    try:
        return modelo.model_validate_json(crudo or b"{}")
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Datos inválidos"
        ) from exc


def _ventana_abierta(last_inbound_at: datetime | None, now: datetime | None = None) -> bool:
    if last_inbound_at is None:
        return False
    ref = now or datetime.now(UTC)
    dt = last_inbound_at if last_inbound_at.tzinfo else last_inbound_at.replace(tzinfo=UTC)
    return (ref - dt) <= timedelta(hours=24)


async def _verificar_peticion(request: Request) -> tuple[str, bytes]:
    return await verificar_peticion_arm(request, permitir_plataforma=False, settings=get_settings())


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
                skip_simulated=omitir_simulados(settings),
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - queda pendiente en outbox
        logger.warning("bandeja_dispatch_failed", error=str(exc)[:200])


def _estado_conversacion(
    status_conv: str,
    tomada_por: str | None,
    pausa_hasta: datetime | None = None,
) -> str:
    if pausa_hasta is not None:
        return "tomada"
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

    async with get_db_connection(settings, register_pgvector=False) as conn:
        tiene_plat = await tablas_plataforma(conn)
        col_identidad = (
            "(SELECT ia.resource_id FROM identidad_arm ia WHERE ia.customer_id = c.customer_id)"
            if tiene_plat
            else "NULL::text"
        )
        col_pausa = (
            "(SELECT pd.hasta FROM pausas_dueno pd "
            "WHERE pd.tenant_id = c.tenant_id AND pd.conversation_id = c.id AND pd.hasta > NOW())"
            if tiene_plat
            else "NULL::timestamptz"
        )
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT
                    c.id,
                    c.customer_id,
                    c.status,
                    c.last_inbound_at,
                    c.updated_at,
                    cu.display_name,
                    cu.phone_number,
                    cu.business_scoped_user_id,
                    {col_identidad} AS arm_resource_id,
                    {col_pausa} AS pausa_hasta,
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
                    ) AS ultimo_en,
                    (
                        SELECT e.payload FROM conversation_events e
                        WHERE e.tenant_id = c.tenant_id AND e.conversation_id = c.id
                          AND e.kind = 'lead'
                        ORDER BY e.id DESC
                        LIMIT 1
                    ) AS lead,
                    (
                        SELECT (e.payload->>'silenciado')::boolean FROM conversation_events e
                        WHERE e.tenant_id = c.tenant_id AND e.conversation_id = c.id
                          AND e.kind = 'recordatorio'
                        ORDER BY e.id DESC
                        LIMIT 1
                    ) AS silenciado,
                    (
                        SELECT MAX(o.created_at) FROM outbox_messages o
                        WHERE o.tenant_id = c.tenant_id AND o.conversation_id = c.id
                          AND o.status = 'sent'
                          AND o.idempotency_key LIKE 'seguimiento:%%'
                    ) AS recordado_en,
                    ARRAY(
                        SELECT e.payload->>'codigo' FROM conversation_events e
                        WHERE e.tenant_id = c.tenant_id AND e.conversation_id = c.id
                          AND e.kind = 'lead' AND e.payload->>'seguimiento' = 'enviado'
                          AND e.payload->>'codigo' <> ''
                    ) AS pedidos_recordados,
                    (
                        SELECT MAX(i.id) FROM inbox_messages i
                        WHERE i.tenant_id = c.tenant_id AND i.conversation_id = c.id
                    ) AS ultimo_id,
                    EXISTS (
                        SELECT 1 FROM outbox_messages o
                        WHERE o.tenant_id = c.tenant_id AND o.conversation_id = c.id
                          AND o.author_role = 'human'
                          AND o.created_at > c.last_inbound_at - interval '1 day'
                    ) AS le_escribio_persona
                FROM conversations c
                JOIN customers cu ON cu.id = c.customer_id
                WHERE c.tenant_id = %s
                ORDER BY ultimo_en DESC
                LIMIT %s
                """,
                (tenant_id, limite),
            )
            rows: list[dict[str, Any]] = await cur.fetchall()

    filtro_q = q.strip().lower()
    salida: list[dict[str, Any]] = []
    for r in rows:
        pausa_hasta = r.get("pausa_hasta") if isinstance(r.get("pausa_hasta"), datetime) else None
        est = _estado_conversacion(str(r["status"]), r.get("tomada_por"), pausa_hasta)
        if estado and est != estado:
            continue
        res_id = str(r.get("arm_resource_id") or "") or (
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
        lead = r.get("lead") or {}
        proximo = None
        if est == "agente" and r.get("last_inbound_at") and not r.get("le_escribio_persona"):
            proximo = proxima_hora(
                settings,
                ultimo_cliente=r["last_inbound_at"],
                lead=lead,
                ultimo=r.get("ultimo_id"),
            )
        tomada_por_val = (
            "Celular del negocio"
            if pausa_hasta is not None
            else (r.get("tomada_por") if est == "tomada" else None)
        )
        salida.append(
            {
                "id": str(r["id"]),
                "resourceId": res_id,
                "nombre": nombre,
                "estado": est,
                "tomadaPor": tomada_por_val,
                "pausaHasta": pausa_hasta.isoformat() if pausa_hasta is not None else None,
                "ultimoMensaje": previa,
                "ultimoEn": ultimo_en.isoformat()
                if isinstance(ultimo_en, datetime)
                else str(ultimo_en or ""),
                "ventana24hAbierta": _ventana_abierta(r.get("last_inbound_at")),
                "motivo": r.get("motivo"),
                "nivel": lead.get("nivel"),
                "seguimiento": lead.get("seguimiento"),
                "resumen": lead.get("motivo"),
                "recordatorio": {
                    "enviadoEn": r["recordado_en"].isoformat() if r.get("recordado_en") else None,
                    "proximoEn": proximo.isoformat() if proximo else None,
                    "pedidos": r.get("pedidos_recordados") or [],
                    "silenciado": bool(r.get("silenciado")),
                },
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

    async with get_db_connection(settings, register_pgvector=False) as conn:
        tiene_plat = await tablas_plataforma(conn)
        col_pausa = (
            "(SELECT pd.hasta FROM pausas_dueno pd "
            "WHERE pd.tenant_id = c.tenant_id AND pd.conversation_id = c.id AND pd.hasta > NOW())"
            if tiene_plat
            else "NULL::timestamptz"
        )
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT c.id, c.customer_id, c.status, c.last_inbound_at, c.updated_at,
                       cu.display_name, cu.phone_number, cu.business_scoped_user_id,
                       {col_pausa} AS pausa_hasta,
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
            conv: dict[str, Any] | None = await cur.fetchone()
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
                        ) AS media_id,
                        NULL::text AS media_url,
                        i.id AS orden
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
                        CASE WHEN COALESCE(
                            o.payload_json->>'image_base64',
                            o.payload_json->'header_image'->>'image_base64'
                        ) IS NOT NULL THEN 'salida/' || o.id::text END AS media_id,
                        COALESCE(
                            o.payload_json->>'image_url',
                            o.payload_json->'header_image'->>'image_url'
                        ) AS media_url,
                        o.id AS orden
                    FROM outbox_messages o
                    WHERE o.tenant_id = %(tenant)s AND o.conversation_id = %(conv)s
                ) msgs
                WHERE (%(antes)s::timestamptz IS NULL OR fecha < %(antes)s::timestamptz)
                ORDER BY fecha DESC, orden DESC
                LIMIT %(limite)s
                """,
                {"tenant": tenant_id, "conv": conv_id, "antes": antes_dt, "limite": limite},
            )
            rows: list[dict[str, Any]] = await cur.fetchall()
        nota = (
            None
            if antes_dt
            else await nota_del_lead(conn, tenant_id=tenant_id, conversation_id=conv_id)
        )
        cust_id = conv.get("customer_id")
        if cust_id is not None:
            conv_res_id = await resolver_resource_id(
                conn,
                tenant_id=tenant_id,
                customer_id=int(cust_id),
                phone_number=conv.get("phone_number"),
                business_scoped_user_id=conv.get("business_scoped_user_id"),
            )
            await conn.commit()
        else:
            conv_res_id = (
                build_resource_id(
                    phone_number=conv.get("phone_number"),
                    business_scoped_user_id=conv.get("business_scoped_user_id"),
                )
                or ""
            )

    pausa_hasta = conv.get("pausa_hasta") if isinstance(conv.get("pausa_hasta"), datetime) else None
    est = _estado_conversacion(str(conv["status"]), conv.get("tomada_por"), pausa_hasta)
    tomada_por_det = (
        "Celular del negocio"
        if pausa_hasta is not None
        else (conv.get("tomada_por") if est == "tomada" else None)
    )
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
            "mediaUrl": r.get("media_url"),
        }
        for r in reversed(rows)
    ]
    if nota:
        mensajes.append(nota)
    return {
        "conversacion": {
            "id": str(conv["id"]),
            "resourceId": conv_res_id,
            "nombre": str(conv.get("display_name") or "").strip() or None,
            "estado": est,
            "tomadaPor": tomada_por_det,
            "pausaHasta": pausa_hasta.isoformat() if pausa_hasta is not None else None,
            "ventana24hAbierta": _ventana_abierta(conv.get("last_inbound_at")),
            "motivo": conv.get("motivo"),
        },
        "mensajes": mensajes,
    }


async def _imagen_enviada(tenant_id: str, outbox_id: str) -> Response:
    """La imagen que el agente mandó dentro del mensaje (el QR)."""
    no_esta = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Archivo no encontrado")
    if not re.fullmatch(r"[0-9]{1,18}", outbox_id):
        raise no_esta
    async with (
        get_db_connection(get_settings(), register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT CASE WHEN payload_json ? 'image_base64' THEN payload_json
                        ELSE payload_json->'header_image' END AS imagen
            FROM outbox_messages WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, int(outbox_id)),
        )
        row: dict[str, Any] | None = await cur.fetchone()
    imagen: dict[str, Any] = (row or {}).get("imagen") or {}
    try:
        data = base64.b64decode(str(imagen.get("image_base64") or ""), validate=True)
    except ValueError as exc:
        raise no_esta from exc
    if not data:
        raise no_esta
    return Response(content=data, media_type=str(imagen.get("mime_type") or "image/png"))


@router.get("/media/{media_id:path}")
async def obtener_media(media_id: str, request: Request) -> Response:
    tenant_id, _ = await _verificar_peticion(request)
    if ".." in media_id or media_id.startswith("/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="media_id inválido")
    settings = get_settings()
    if media_id.startswith("salida/"):
        return await _imagen_enviada(tenant_id, media_id.removeprefix("salida/"))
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
    body = _leer(AccionUsuarioBody, raw_body)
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
    body = _leer(AccionUsuarioBody, raw_body)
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
    body = _leer(AccionUsuarioBody, raw_body)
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


_NO_SE_ENVIO = {
    "ocupado": "Ahora no se puede: el cliente está conversando, lo atiende una persona o "
    "pasaron las 24 horas de WhatsApp.",
    "apagado": "El agente está en pausa.",
    "no": "No se envió: este cliente ya compró, dijo que no o su pago está en revisión.",
}


@router.post("/conversaciones/{conv_id}/recordatorio")
async def recordatorio_a_mano(conv_id: int, request: Request) -> dict[str, Any]:
    """«Enviar ahora», «No recordar» y «Volver a recordar» del panel."""
    tenant_id, raw_body = await _verificar_peticion(request)
    body = _leer(RecordarBody, raw_body)
    settings = get_settings()
    if body.accion != "enviar":
        async with get_db_connection(settings, register_pgvector=False) as conn:
            if not await silenciar(
                conn,
                tenant_id=tenant_id,
                conversation_id=conv_id,
                silenciado=body.accion == "silenciar",
                usuario=body.usuario.strip(),
            ):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Conversación no encontrada"
                )
            await conn.commit()
        return {"ok": True, "silenciado": body.accion == "silenciar"}
    if not body.idempotencia.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Datos inválidos"
        )
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            hecho = await recordar_ahora(
                settings,
                tenant_id=tenant_id,
                conversation_id=conv_id,
                idempotencia=body.idempotencia.strip(),
                http=http,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("recordatorio_a_mano_fallo", conversation=conv_id, error=str(exc)[:200])
        return {"ok": False, "mensaje": "No se pudo enviar. Prueba otra vez en un momento."}
    return {"ok": hecho == "enviado", "mensaje": _NO_SE_ENVIO.get(hecho, "")}


@router.post("/conversaciones/{conv_id}/responder")
async def responder_conversacion(
    conv_id: int, request: Request, background: BackgroundTasks
) -> dict[str, Any]:
    tenant_id, raw_body = await _verificar_peticion(request)
    body = _leer(ResponderBody, raw_body)
    settings = get_settings()
    tenant_cfg = settings_for_tenant(settings, tenant_id)
    if not tenant_cfg.kapso_phone_number_id and (
        settings.kapso_api_key.get_secret_value().strip()
        or registro().hay_canales
        or numbers(settings)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conecte su WhatsApp para poder responder",
        )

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
            ultimo = conv.get("last_inbound_at")
            if not isinstance(ultimo, datetime) or not _ventana_abierta(ultimo):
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
