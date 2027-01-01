"""Recupera lo que Kapso recibió y no nos llegó.

Kapso reintenta un aviso unos 50 segundos y después lo abandona. Si este servicio o los avisos de
Kapso estuvieron caídos más que eso, los mensajes siguen en su historial: aquí se leen y entran a
la misma cola que los demás.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from nova.channel.entrada import guardar_entrantes
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.channel.negocios import asegurar_cargado
from nova.channel.tenants import tenant_for_payload
from nova.config import Settings
from nova.infra.db import get_db_connection

logger = structlog.get_logger(__name__)

# Más viejo que esto ya no se puede contestar libremente (ventana de 24 h de WhatsApp).
MAX_ATRAS = timedelta(hours=23)
# Lo recién llegado se deja al webhook, que todavía puede estar reintentando.
MARGEN = timedelta(seconds=90)
MAX_PAGINAS = 20


def _cuando(mensaje: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(mensaje["timestamp"]), tz=UTC)
    except (KeyError, TypeError, ValueError):
        return None


def como_webhook(mensaje: dict[str, Any], phone_number_id: str) -> dict[str, Any]:
    """El historial trae el mismo mensaje que el webhook; solo falta el sobre."""
    kapso = mensaje.get("kapso") or {}
    return {
        "message": mensaje,
        "conversation": {
            "id": kapso.get("whatsapp_conversation_id"),
            "phone_number": kapso.get("phone_number"),
            "contact_name": kapso.get("contact_name"),
            "business_scoped_user_id": mensaje.get("from_user_id"),
        },
        "phone_number_id": phone_number_id,
    }


async def historial(
    settings: Settings, desde: datetime, http: httpx.AsyncClient, *, direccion: str = "inbound"
) -> list[Any]:
    if not settings.kapso_phone_number_id:
        return []
    url = (
        f"{settings.kapso_api_base_url.rstrip('/')}/meta/whatsapp/v24.0/"
        f"{settings.kapso_phone_number_id}/messages"
    )
    params = {
        "direction": direccion,
        "since": desde.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": "100",
        "fields": "kapso(default)",
    }
    encontrados: list[Any] = []
    for _ in range(MAX_PAGINAS):
        resp = await http.get(
            url,
            params=params,
            headers={"X-API-Key": settings.kapso_api_key.get_secret_value()},
        )
        resp.raise_for_status()
        cuerpo = resp.json()
        encontrados.extend(cuerpo.get("data") or [])
        siguiente = (cuerpo.get("paging") or {}).get("next")
        if not siguiente or not cuerpo.get("data"):
            break
        params["after"] = str(siguiente)
    return encontrados


async def recuperar_entrantes(
    settings: Settings, *, desde: datetime, http: httpx.AsyncClient, ahora: datetime | None = None
) -> int:
    """Guarda como pendientes los mensajes del historial que no estaban. Devuelve cuántos."""
    limite = (ahora or datetime.now(UTC)) - MARGEN
    nuevos = 0
    mensajes = [
        (cuando, m)
        for m in await historial(settings, desde, http)
        if isinstance(m, dict)
        and m.get("id")
        and (m.get("kapso") or {}).get("direction") == "inbound"
        and (m.get("kapso") or {}).get("whatsapp_conversation_id")
        and (cuando := _cuando(m)) is not None
        and desde <= cuando <= limite
    ]
    if not mensajes:
        return 0
    await asegurar_cargado(settings)
    async with get_db_connection(settings, register_pgvector=False) as conn:
        for _, mensaje in sorted(mensajes, key=lambda par: par[0]):
            payload = como_webhook(mensaje, settings.kapso_phone_number_id)
            tenant_id = tenant_for_payload(settings, payload)
            if tenant_id is None:
                continue
            normalizados = parse_kapso_webhook(
                payload, tenant_id=tenant_id, idempotency_key=f"historial:{mensaje['id']}"
            )
            guardados, _ = await guardar_entrantes(
                conn, normalizados, tenant_id=tenant_id, payload=payload
            )
            await conn.commit()
            nuevos += len(guardados)
    if nuevos:
        logger.warning("mensajes_recuperados_de_kapso", cuantos=nuevos)
    return nuevos


async def run_recuperar(settings: Settings) -> None:
    """Al arrancar mira hacia atrás; después, solo desde la última lectura que salió bien."""
    inicio = datetime.fromisoformat(settings.recuperar_entrantes_desde.replace("Z", "+00:00"))
    if inicio.tzinfo is None:
        inicio = inicio.replace(tzinfo=UTC)
    ultima: datetime | None = None
    async with httpx.AsyncClient(timeout=20.0) as http:
        while True:
            ahora = datetime.now(UTC)
            desde = max(inicio, ahora - MAX_ATRAS, (ultima or inicio) - timedelta(minutes=10))
            try:
                await recuperar_entrantes(settings, desde=desde, http=http)
                ultima = ahora
            except Exception as exc:  # noqa: BLE001 - Kapso caído: se vuelve a leer desde ahí
                logger.warning("historial_de_kapso_no_disponible", error=str(exc)[:200])
            await asyncio.sleep(settings.recuperar_entrantes_cada)


def recuperar_habilitado(settings: Settings) -> bool:
    """Hay que decir desde cuándo: antes de esa fecha atendía otro y no se contesta."""
    return bool(
        settings.recuperar_entrantes_desde.strip()
        and settings.kapso_api_key.get_secret_value().strip()
        and settings.kapso_phone_number_id
    )
