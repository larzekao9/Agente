"""Rutas internas ARM → Nova para gestión multi-negocio (`/arm/plataforma/*`, 4.2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg
import structlog
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError

from nova.channel.kapso_plataforma import (
    KapsoPlataformaError,
    crear_o_reusar_enlace,
    reintentar_webhook_si_toca,
)
from nova.channel.negocios import (
    AjustesNegocio,
    conversaciones_del_mes,
    recargar,
    registro,
    zona_de,
)
from nova.channel.prueba_agente import ejecutar_prueba_agente
from nova.channel.receta_lista import RecetaInvalidaError, generar_receta_lista
from nova.channel.tenants import numbers
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.turn_service import build_default_arm
from nova.security.arm_events_auth import verificar_peticion_arm

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/arm/plataforma", tags=["arm-plataforma"])


def _leer[T: BaseModel](modelo: type[T], crudo: bytes) -> T:
    try:
        return modelo.model_validate_json(crudo or b"{}")
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Datos inválidos"
        ) from exc


class EnlaceBody(BaseModel):
    nombre: str = Field(default="", max_length=120)
    arm_url_publica: str = Field(..., min_length=1, max_length=300)


class AsignarNumeroBody(BaseModel):
    phone_number_id: str = Field(..., min_length=1, max_length=120)
    numero_visible: str | None = Field(default=None, max_length=60)


class PausaGeneralBody(BaseModel):
    pausada: bool
    motivo: str = Field(default="", max_length=300)
    quien: str = Field(default="admin", max_length=120)


class ResumenBody(BaseModel):
    mes: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")


class ProbarBody(BaseModel):
    texto: str = Field(..., min_length=1, max_length=500)
    historial: list[dict[str, str]] = Field(default_factory=list, max_length=20)
    estado: dict[str, Any] = Field(default_factory=dict)
    agente: dict[str, Any] = Field(default_factory=dict)


class RecetaBody(BaseModel):
    filas: list[list[str | int | float | None]] = Field(..., min_length=1, max_length=40)


@router.post("/negocio")
async def actualizar_negocio(request: Request) -> dict[str, Any]:
    """Recibe la foto completa del negocio desde el ARM; gana la versión mayor (4.1)."""
    tenant_id, raw_body = await verificar_peticion_arm(request, permitir_plataforma=False)
    ajustes = _leer(AjustesNegocio, raw_body)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO tenants (tenant_id, name)
                VALUES (%s, %s)
                ON CONFLICT (tenant_id) DO UPDATE SET name = EXCLUDED.name
                """,
                (tenant_id, ajustes.nombre or tenant_id),
            )
            await cur.execute(
                "SELECT version FROM negocio_ajustes WHERE tenant_id = %s FOR UPDATE",
                (tenant_id,),
            )
            actual = await cur.fetchone()
            if actual is not None and int(str(actual["version"])) >= ajustes.version:
                vigente = int(str(actual["version"]))
                await conn.commit()
                return {"version": vigente}

            await cur.execute(
                """
                INSERT INTO negocio_ajustes (tenant_id, version, ajustes_json, updated_at)
                VALUES (%s, %s, %s::jsonb, NOW())
                ON CONFLICT (tenant_id) DO UPDATE SET
                    version = EXCLUDED.version,
                    ajustes_json = EXCLUDED.ajustes_json,
                    updated_at = NOW()
                """,
                (tenant_id, ajustes.version, ajustes.model_dump_json()),
            )
        await conn.commit()

    await recargar(settings)
    return {"version": ajustes.version}


@router.post("/estado")
async def estado_negocio(request: Request) -> dict[str, Any]:
    """Devuelve versión vigente, canal de WhatsApp, últimos mensajes y conversaciones del mes."""
    tenant_id, _ = await verificar_peticion_arm(request, permitir_plataforma=False)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT version, ajustes_json FROM negocio_ajustes WHERE tenant_id = %s",
                (tenant_id,),
            )
            row_aj = await cur.fetchone()

            await cur.execute(
                """
                SELECT estado, external_id, numero_visible, enlace_url, ultimo_error
                FROM canales_negocio
                WHERE tenant_id = %s AND tipo = 'whatsapp'
                """,
                (tenant_id,),
            )
            row_canal = await cur.fetchone()

            await cur.execute(
                "SELECT MAX(received_at) AS ult FROM inbox_messages WHERE tenant_id = %s",
                (tenant_id,),
            )
            row_in = await cur.fetchone()

            await cur.execute(
                "SELECT MAX(sent_at) AS ult FROM outbox_messages WHERE tenant_id = %s "
                "AND status = 'sent'",
                (tenant_id,),
            )
            row_out = await cur.fetchone()

        zona = "America/La_Paz"
        aj_raw = row_aj.get("ajustes_json") if row_aj else None
        if isinstance(aj_raw, dict):
            zona = str(aj_raw.get("zona_horaria") or zona)
        conv_mes = await conversaciones_del_mes(
            conn, tenant_id=tenant_id, zona_horaria=zona, usar_cache=False
        )
        await conn.commit()

    canal_estado = "sin_conectar"
    numero_visible: str | None = None
    enlace_url: str | None = None
    ultimo_error: str | None = None

    if row_canal is not None:
        canal_estado = str(row_canal["estado"])
        raw_num = row_canal.get("numero_visible") or row_canal.get("external_id")
        numero_visible = str(raw_num) if raw_num is not None else None
        raw_enlace = row_canal.get("enlace_url")
        enlace_url = str(raw_enlace) if raw_enlace is not None else None
        raw_err = row_canal.get("ultimo_error")
        ultimo_error = str(raw_err) if raw_err is not None else None
        if canal_estado == "con_falla" and row_canal.get("external_id"):
            http_client = getattr(request.app.state, "kapso_plataforma_client", None)
            nuevo = await reintentar_webhook_si_toca(
                settings,
                tenant_id=tenant_id,
                phone_number_id=str(row_canal["external_id"]),
                http_client=http_client,
            )
            canal_estado = nuevo
            if nuevo == "conectado":
                ultimo_error = None
    else:
        # Un número que viene del entorno se informa como conectado (caso dueño hoy).
        env_nums = numbers(settings)
        env_match = next((n for n, e in env_nums.items() if e.tenant_id == tenant_id), None)
        if env_match or (
            tenant_id == settings.nova_default_tenant_id and settings.kapso_phone_number_id
        ):
            canal_estado = "conectado"
            numero_visible = env_match or settings.kapso_phone_number_id

    ult_in = row_in["ult"] if row_in else None
    ult_out = row_out["ult"] if row_out else None
    return {
        "version": int(str(row_aj["version"])) if row_aj else 0,
        "canal": {
            "estado": canal_estado,
            "numero_visible": numero_visible,
            "enlace_url": enlace_url,
            "ultimo_error": ultimo_error,
        },
        "ultimo_recibido": ult_in.isoformat() if isinstance(ult_in, datetime) else None,
        "ultimo_enviado": ult_out.isoformat() if isinstance(ult_out, datetime) else None,
        "conversaciones_mes": conv_mes,
    }


@router.post("/whatsapp/enlace")
async def crear_enlace_whatsapp(request: Request) -> dict[str, Any]:
    """Crea o reutiliza un enlace de conexión de WhatsApp en Kapso (4.3)."""
    tenant_id, raw_body = await verificar_peticion_arm(request, permitir_plataforma=False)
    body = _leer(EnlaceBody, raw_body)
    settings = get_settings()
    http_client = getattr(request.app.state, "kapso_plataforma_client", None)
    try:
        return await crear_o_reusar_enlace(
            settings,
            tenant_id=tenant_id,
            nombre=body.nombre,
            arm_url_publica=body.arm_url_publica,
            http_client=http_client,
        )
    except KapsoPlataformaError as exc:
        raise HTTPException(
            status_code=exc.status_code or status.HTTP_502_BAD_GATEWAY, detail=str(exc)
        ) from exc


@router.post("/whatsapp/numero")
async def asignar_numero_whatsapp(request: Request) -> dict[str, Any]:
    """Asigna manualmente un phone_number_id existente a un negocio (solo /admin)."""
    tenant_id, raw_body = await verificar_peticion_arm(request, permitir_plataforma=False)
    body = _leer(AsignarNumeroBody, raw_body)
    settings = get_settings()

    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (tenant_id, tenant_id),
                )
                await cur.execute(
                    """
                    SELECT tenant_id FROM canales_negocio
                    WHERE proveedor = 'kapso' AND external_id = %s AND tenant_id <> %s
                    """,
                    (body.phone_number_id, tenant_id),
                )
                if await cur.fetchone() is not None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Ese número ya pertenece a otro negocio.",
                    )
                await cur.execute(
                    """
                    INSERT INTO canales_negocio (
                        tenant_id, tipo, proveedor, external_id, numero_visible,
                        estado, conectado_en
                    )
                    VALUES (%s, 'whatsapp', 'kapso', %s, %s, 'conectado', NOW())
                    ON CONFLICT (tenant_id, tipo) DO UPDATE SET
                        external_id = EXCLUDED.external_id,
                        numero_visible = COALESCE(
                            EXCLUDED.numero_visible, canales_negocio.numero_visible
                        ),
                        estado = 'conectado',
                        enlace_url = NULL,
                        enlace_expira_en = NULL,
                        ultimo_error = NULL,
                        conectado_en = COALESCE(canales_negocio.conectado_en, NOW()),
                        updated_at = NOW()
                    """,
                    (tenant_id, body.phone_number_id, body.numero_visible),
                )
            await conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ese número ya pertenece a otro negocio.",
        ) from exc

    await recargar(settings)
    return {"ok": True}


@router.post("/whatsapp/desconectar")
async def desconectar_whatsapp(request: Request) -> dict[str, Any]:
    """Desconecta el canal localmente y libera external_id sin borrar nada en Kapso."""
    tenant_id, _ = await verificar_peticion_arm(request, permitir_plataforma=False)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE canales_negocio
                SET estado = 'desconectado',
                    external_id = NULL,
                    enlace_url = NULL,
                    enlace_expira_en = NULL,
                    updated_at = NOW()
                WHERE tenant_id = %s AND tipo = 'whatsapp'
                """,
                (tenant_id,),
            )
        await conn.commit()
    await recargar(settings)
    return {"ok": True}


@router.post("/probar")
async def probar_agente(request: Request) -> dict[str, Any]:
    """Prueba del agente desde el panel sin escribir en ninguna base (6.3)."""
    tenant_id, raw_body = await verificar_peticion_arm(request, permitir_plataforma=False)
    body = _leer(ProbarBody, raw_body)
    settings = get_settings()
    inyectado = getattr(request.app.state, "prueba_arm_client", None)
    if inyectado is not None:
        arm_real = inyectado
    else:
        ajustes, _ = registro().por_tenant.get(tenant_id, (None, None))
        if ajustes is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Guarde los ajustes de su agente e intente de nuevo",
            )
        arm_real = build_default_arm(settings, tenant_id, permitir_global_sin_registro=False)
        if arm_real is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Guarde los ajustes de su agente e intente de nuevo",
            )
    gateway = getattr(request.app.state, "prueba_model_gateway", None)
    return await ejecutar_prueba_agente(
        settings=settings,
        tenant_id=tenant_id,
        texto=body.texto,
        historial=body.historial,
        estado=body.estado,
        agente=body.agente,
        arm_real=arm_real,
        gateway=gateway,
    )


@router.post("/receta")
async def receta_lista(request: Request) -> dict[str, Any]:
    """Describe la estructura de una lista de productos con IA (7.2)."""
    _tenant_id, raw_body = await verificar_peticion_arm(request, permitir_plataforma=False)
    body = _leer(RecetaBody, raw_body)
    settings = get_settings()
    gateway = getattr(request.app.state, "receta_model_gateway", None)
    try:
        receta = await generar_receta_lista(settings=settings, filas=body.filas, gateway=gateway)
    except RecetaInvalidaError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return receta.model_dump()


@router.post("/resumen")
async def resumen_plataforma(request: Request) -> dict[str, Any]:
    """Resumen mensual agrupado por negocio en consultas únicas (sin N+1, 4.2)."""
    _, raw_body = await verificar_peticion_arm(request, permitir_plataforma=True)
    body = _leer(ResumenBody, raw_body)
    settings = get_settings()

    zona = zona_de("America/La_Paz")
    ahora_local = datetime.now(UTC).astimezone(zona)
    if body.mes:
        y, m = (int(x) for x in body.mes.split("-"))
        inicio = datetime(y, m, 1, tzinfo=zona)
    else:
        inicio = ahora_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fin = (
        datetime(inicio.year + 1, 1, 1, tzinfo=zona)
        if inicio.month == 12
        else datetime(inicio.year, inicio.month + 1, 1, tzinfo=zona)
    )
    inicio_utc, fin_utc = inicio.astimezone(UTC), fin.astimezone(UTC)

    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("SELECT pausada, motivo FROM plataforma_control WHERE id = 1")
        ctrl = await cur.fetchone()

        await cur.execute(
            """
            WITH t AS (
                SELECT tenant_id FROM tenants
            ),
            trazas AS (
                SELECT
                    tenant_id,
                    COUNT(DISTINCT (
                        conversation_id, (created_at AT TIME ZONE 'America/La_Paz')::date
                    ))
                        FILTER (WHERE route <> 'emergency' AND COALESCE(model_tier, '') <> 'none')
                        AS conversaciones_mes,
                    COALESCE(SUM(prompt_tokens) * 0.000001 + SUM(completion_tokens) * 0.000005, 0)
                        AS costo_ia_usd
                FROM turn_traces
                WHERE created_at >= %s AND created_at < %s
                GROUP BY tenant_id
            ),
            errores AS (
                SELECT tenant_id, COUNT(*)::int AS errores_24h
                FROM operational_alerts
                WHERE created_at >= NOW() - interval '24 hours'
                GROUP BY tenant_id
            ),
            fallidos AS (
                SELECT tenant_id, COUNT(*)::int AS mensajes_fallidos
                FROM outbox_messages
                WHERE status = 'failed' AND created_at >= NOW() - interval '24 hours'
                GROUP BY tenant_id
            ),
            ult_in AS (
                SELECT tenant_id, MAX(received_at) AS ultimo_recibido
                FROM inbox_messages
                GROUP BY tenant_id
            ),
            ult_out AS (
                SELECT tenant_id, MAX(sent_at) AS ultimo_enviado
                FROM outbox_messages
                WHERE status = 'sent'
                GROUP BY tenant_id
            )
            SELECT
                t.tenant_id,
                COALESCE(tr.conversaciones_mes, 0)::int AS conversaciones_mes,
                COALESCE(tr.costo_ia_usd, 0)::float AS costo_ia_usd,
                COALESCE(er.errores_24h, 0)::int AS errores_24h,
                COALESCE(fa.mensajes_fallidos, 0)::int AS mensajes_fallidos,
                ui.ultimo_recibido,
                uo.ultimo_enviado,
                COALESCE(cn.estado, 'sin_conectar') AS canal_estado,
                cn.numero_visible
            FROM t
            LEFT JOIN trazas tr ON tr.tenant_id = t.tenant_id
            LEFT JOIN errores er ON er.tenant_id = t.tenant_id
            LEFT JOIN fallidos fa ON fa.tenant_id = t.tenant_id
            LEFT JOIN ult_in ui ON ui.tenant_id = t.tenant_id
            LEFT JOIN ult_out uo ON uo.tenant_id = t.tenant_id
            LEFT JOIN canales_negocio cn ON cn.tenant_id = t.tenant_id AND cn.tipo = 'whatsapp'
            """,
            (inicio_utc, fin_utc),
        )
        filas = await cur.fetchall()

    env_nums = numbers(settings)
    env_por_tenant = {e.tenant_id: n for n, e in env_nums.items()}
    negocios: dict[str, Any] = {}
    for r in filas:
        tid = str(r["tenant_id"])
        canal_estado = str(r["canal_estado"])
        numero_visible = r["numero_visible"]
        if canal_estado == "sin_conectar":
            env_num = env_por_tenant.get(tid) or (
                settings.kapso_phone_number_id
                if tid == settings.nova_default_tenant_id and settings.kapso_phone_number_id
                else None
            )
            if env_num:
                canal_estado = "conectado"
                numero_visible = numero_visible or env_num
        negocios[tid] = {
            "tenant_id": tid,
            "conversaciones_mes": int(str(r["conversaciones_mes"])),
            "costo_ia_usd": round(float(str(r["costo_ia_usd"])), 4),
            "costo_whatsapp_usd": None,
            "errores_24h": int(str(r["errores_24h"])),
            "mensajes_fallidos": int(str(r["mensajes_fallidos"])),
            "ultimo_recibido": (
                r["ultimo_recibido"].isoformat()
                if isinstance(r["ultimo_recibido"], datetime)
                else None
            ),
            "ultimo_enviado": (
                r["ultimo_enviado"].isoformat()
                if isinstance(r["ultimo_enviado"], datetime)
                else None
            ),
            "canal_estado": canal_estado,
            "numero_visible": numero_visible,
        }

    return {
        "pausada": bool(ctrl and ctrl["pausada"]),
        "motivo": str(ctrl["motivo"]) if ctrl else "",
        "negocios": negocios,
        "en_memoria_pausada": registro().plataforma_pausada,
    }


@router.post("/pausa-general")
async def pausa_general(request: Request) -> dict[str, Any]:
    """Activa o desactiva la pausa general de toda la plataforma (4.2)."""
    _, raw_body = await verificar_peticion_arm(request, permitir_plataforma=True)
    body = _leer(PausaGeneralBody, raw_body)
    settings = get_settings()

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO plataforma_control (id, pausada, motivo, updated_by, updated_at)
                VALUES (1, %s, %s, %s, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    pausada = EXCLUDED.pausada,
                    motivo = EXCLUDED.motivo,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
                """,
                (body.pausada, body.motivo, body.quien),
            )
            # El registro exige un negocio existente: la pausa no puede fallar por eso.
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (settings.nova_default_tenant_id, settings.nova_default_tenant_id),
            )
            await cur.execute(
                """
                INSERT INTO audit_logs (
                    tenant_id, actor_username, actor_role, action,
                    resource_type, resource_id, details_json
                )
                VALUES (%s, %s, 'admin', 'pausa_general', 'plataforma', '1', %s::jsonb)
                """,
                (
                    settings.nova_default_tenant_id,
                    body.quien,
                    json.dumps({"pausada": body.pausada, "motivo": body.motivo}),
                ),
            )
        await conn.commit()

    await recargar(settings)
    return {"ok": True, "pausada": body.pausada}
