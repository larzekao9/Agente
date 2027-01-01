"""Registro en memoria de negocios, canales, modos de atención y consumo mensual."""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import psycopg
import structlog
from pydantic import BaseModel, ConfigDict, Field

from nova.config import Settings
from nova.infra.db import get_db_connection

logger = structlog.get_logger(__name__)

_DIAS_SEMANA = (
    "lunes",
    "martes",
    "miercoles",
    "jueves",
    "viernes",
    "sabado",
    "domingo",
)
_DIAS_CON_TILDE = {
    "miercoles": ("miercoles", "miércoles"),
    "sabado": ("sabado", "sábado"),
}


class TramoHorario(BaseModel):
    model_config = ConfigDict(extra="ignore")
    desde: str
    hasta: str


class AjustesAgente(BaseModel):
    model_config = ConfigDict(extra="ignore")
    encendido: bool = True
    nombre: str = ""
    trato: Literal["usted", "tu"] = "usted"
    atiende: Literal["siempre", "fuera_de_horario"] = "siempre"
    indicaciones: str = ""


class AjustesNegocio(BaseModel):
    """Foto completa del negocio enviada por el ARM (4.1)."""

    model_config = ConfigDict(extra="ignore")
    version: int = 0
    nombre: str = ""
    servicio: Literal["activo", "suspendido"] = "activo"
    credencial_version: int = 1
    zona_horaria: str = "America/La_Paz"
    horario: dict[str, list[TramoHorario]] = Field(default_factory=dict)
    moneda: str = "Bs"
    limite_conversaciones: int = 0
    agente: AjustesAgente = Field(default_factory=AjustesAgente)


class CanalNegocio(BaseModel):
    model_config = ConfigDict(extra="ignore")
    tenant_id: str
    external_id: str | None = None
    numero_visible: str | None = None
    estado: str = "conectando"
    customer_id: str | None = None
    enlace_url: str | None = None
    enlace_expira_en: datetime | None = None
    webhook_id: str | None = None
    ultimo_error: str | None = None


@dataclass(frozen=True)
class Registro:
    canales: dict[str, str] = field(default_factory=dict)
    por_tenant: dict[str, tuple[AjustesNegocio | None, CanalNegocio | None]] = field(
        default_factory=dict
    )
    plataforma_pausada: bool = False
    hay_canales: bool = False
    hay_ajustes: bool = False
    # False = todavía no se pudo leer la base: no se sabe qué números ni qué negocios hay.
    cargado: bool = True

    def __post_init__(self) -> None:
        if not self.hay_canales and (
            self.canales or any(canal is not None for _, canal in self.por_tenant.values())
        ):
            object.__setattr__(self, "hay_canales", True)
        if not self.hay_ajustes and any(
            ajustes is not None for ajustes, _ in self.por_tenant.values()
        ):
            object.__setattr__(self, "hay_ajustes", True)


_REGISTRO: Registro = Registro(cargado=False)
_AVISO_SIN_TABLAS: bool = False
_ULTIMA_RECARGA_MONOTONIC: float = 0.0
_CACHE_CONSUMO: dict[str, tuple[float, int]] = {}
_TTL_CONSUMO_S = 60.0


def registro() -> Registro:
    """Accesor síncrono del registro actual en memoria."""
    return _REGISTRO


def fijar_registro(nuevo: Registro) -> None:
    """Reemplaza el registro en memoria (usado por recargar y pruebas)."""
    global _REGISTRO
    _REGISTRO = nuevo


def calcular_clave_arm(secreto: str, tenant_id: str, version: int) -> str:
    """Clave determinista del ARM por negocio (`credencial.md`)."""
    msg = f"arm-api:{tenant_id}:{version}".encode()
    digest = hmac.new(secreto.encode(), msg, hashlib.sha256).hexdigest()
    return f"arm_plt_{digest}"


async def recargar(settings: Settings) -> Registro:
    """Lee ajustes, canales y pausa general en una conexión y reemplaza el registro de una vez."""
    global _AVISO_SIN_TABLAS, _ULTIMA_RECARGA_MONOTONIC
    try:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT tenant_id, version, ajustes_json FROM negocio_ajustes")
            filas_ajustes = await cur.fetchall()

            await cur.execute(
                """
                SELECT tenant_id, external_id, numero_visible, estado, customer_id,
                       enlace_url, enlace_expira_en, webhook_id, ultimo_error
                FROM canales_negocio
                WHERE tipo = 'whatsapp'
                """
            )
            filas_canales = await cur.fetchall()

            await cur.execute("SELECT EXISTS (SELECT 1 FROM canales_negocio) AS hay")
            fila_hay_canales = await cur.fetchone()
            hay_canales = bool(fila_hay_canales and fila_hay_canales.get("hay"))

            await cur.execute("SELECT pausada FROM plataforma_control WHERE id = 1")
            fila_ctrl = await cur.fetchone()
    except psycopg.errors.UndefinedTable:
        if not _AVISO_SIN_TABLAS:
            logger.warning("tablas_plataforma_ausentes_usando_registro_vacio")
            _AVISO_SIN_TABLAS = True
        vacio = Registro()
        fijar_registro(vacio)
        _ULTIMA_RECARGA_MONOTONIC = time.monotonic()
        return vacio

    ajustes_map: dict[str, AjustesNegocio] = {}
    for row in filas_ajustes:
        tid = str(row["tenant_id"])
        raw_json = row["ajustes_json"]
        raw: dict[str, Any] = dict(raw_json) if isinstance(raw_json, dict) else {}
        raw.setdefault("version", int(str(row["version"])))
        try:
            ajustes_map[tid] = AjustesNegocio.model_validate(raw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ajustes_negocio_invalidos", tenant_id=tid, error=str(exc)[:160])

    canales_por_ext: dict[str, str] = {}
    canales_map: dict[str, CanalNegocio] = {}
    for row in filas_canales:
        canal = CanalNegocio.model_validate(dict(row))
        canales_map[canal.tenant_id] = canal
        if canal.estado == "conectado" and canal.external_id:
            canales_por_ext[canal.external_id] = canal.tenant_id

    todos = set(ajustes_map) | set(canales_map)
    por_tenant = {tid: (ajustes_map.get(tid), canales_map.get(tid)) for tid in todos}
    pausada = bool(fila_ctrl and fila_ctrl.get("pausada"))
    nuevo = Registro(
        canales=canales_por_ext,
        por_tenant=por_tenant,
        plataforma_pausada=pausada,
        hay_canales=hay_canales,
        hay_ajustes=bool(filas_ajustes),
    )
    fijar_registro(nuevo)
    _ULTIMA_RECARGA_MONOTONIC = time.monotonic()
    return nuevo


class RegistroNoCargadoError(RuntimeError):
    """La base no respondió: atender ahora podría mezclar negocios."""


async def asegurar_cargado(settings: Settings) -> Registro:
    """Exige haber leído los negocios al menos una vez antes de atender o enviar."""
    if _REGISTRO.cargado:
        return _REGISTRO
    try:
        return await recargar(settings)
    except Exception as exc:
        raise RegistroNoCargadoError("Aún no se pudo leer la lista de negocios") from exc


async def recargar_si_toca(settings: Settings, min_intervalo: float = 5.0) -> Registro:
    """Recarga el registro como máximo una vez cada `min_intervalo` segundos."""
    if time.monotonic() - _ULTIMA_RECARGA_MONOTONIC < min_intervalo:
        return _REGISTRO
    try:
        return await recargar(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning("recargar_registro_fallo", error=str(exc)[:160])
        return _REGISTRO


def _parse_hhmm(hhmm: str) -> int | None:
    partes = hhmm.strip().split(":")
    if len(partes) != 2:
        return None
    try:
        h, m = int(partes[0]), int(partes[1])
    except ValueError:
        return None
    if not (0 <= h <= 24 and 0 <= m <= 59):
        return None
    return h * 60 + m


def zona_de(zona_horaria: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(zona_horaria or "America/La_Paz")
    except Exception:  # noqa: BLE001
        return ZoneInfo("America/La_Paz")


def esta_abierta(
    horario: dict[str, list[TramoHorario]],
    zona_horaria: str,
    momento: datetime,
) -> bool:
    """True si la tienda está abierta en `momento`. Cierre incluido como cerrado."""
    local = momento.astimezone(zona_de(zona_horaria))
    clave = _DIAS_SEMANA[local.weekday()]
    tramos: list[TramoHorario] = []
    for k in _DIAS_CON_TILDE.get(clave, (clave,)):
        if k in horario:
            tramos = horario[k]
            break
    if not tramos:
        return False
    minuto = local.hour * 60 + local.minute
    for t in tramos:
        ini = _parse_hhmm(t.desde)
        fin = _parse_hhmm(t.hasta)
        if ini is not None and fin is not None and ini <= minuto < fin:
            return True
    return False


def modo_del_negocio(
    ajustes: AjustesNegocio | None,
    plataforma_pausada: bool,
    momento: datetime,
    consumo: int,
    *,
    es_nueva_hoy: bool = True,
) -> Literal["normal", "personas", "silencio"]:
    """Decide cómo responde el negocio en este turno (2.5)."""
    if ajustes is None:
        return "normal"
    if plataforma_pausada or ajustes.servicio == "suspendido":
        return "personas"
    if not ajustes.agente.encendido:
        return "silencio"
    if ajustes.agente.atiende == "fuera_de_horario" and esta_abierta(
        ajustes.horario, ajustes.zona_horaria, momento
    ):
        return "silencio"
    if (
        es_nueva_hoy
        and ajustes.limite_conversaciones > 0
        and consumo * 10 >= ajustes.limite_conversaciones * 11
    ):
        return "personas"
    return "normal"


async def conversaciones_del_mes(
    conn: Any,
    *,
    tenant_id: str,
    zona_horaria: str = "America/La_Paz",
    ahora: datetime | None = None,
    usar_cache: bool = True,
) -> int:
    """Conversaciones atendidas en el mes calendario del negocio (caché de 60 s)."""
    ahora_m = time.monotonic()
    if usar_cache and tenant_id in _CACHE_CONSUMO:
        ts, valor = _CACHE_CONSUMO[tenant_id]
        if ahora_m - ts < _TTL_CONSUMO_S:
            return valor
    zona = zona_de(zona_horaria)
    ref = (ahora or datetime.now(UTC)).astimezone(zona)
    inicio_mes = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT COUNT(DISTINCT (conversation_id, (created_at AT TIME ZONE %s)::date)) AS total
            FROM turn_traces
            WHERE tenant_id = %s
              AND created_at >= %s
              AND route <> 'emergency'
              AND COALESCE(model_tier, '') <> 'none'
            """,
            (zona.key, tenant_id, inicio_mes),
        )
        row = await cur.fetchone()
    total = int(row["total"]) if row and row["total"] is not None else 0
    if usar_cache:
        _CACHE_CONSUMO[tenant_id] = (ahora_m, total)
    return total


async def es_conversacion_nueva_hoy(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    zona_horaria: str = "America/La_Paz",
    ahora: datetime | None = None,
) -> bool:
    """True si esta conversación aún no tiene traza hoy en la zona del negocio."""
    zona = zona_de(zona_horaria)
    ref = (ahora or datetime.now(UTC)).astimezone(zona)
    inicio_dia = ref.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT 1 FROM turn_traces
            WHERE tenant_id = %s
              AND conversation_id = %s
              AND created_at >= %s
              AND route <> 'emergency'
              AND COALESCE(model_tier, '') <> 'none'
            LIMIT 1
            """,
            (tenant_id, str(conversation_id), inicio_dia),
        )
        return (await cur.fetchone()) is None
