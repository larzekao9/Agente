"""Vacía la cola de salida: reintentos y envíos que quedaron a medias."""

from __future__ import annotations

import asyncio

import structlog

from nova.channel.delivery import expire_stale, mark_stale_sending
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.tenants import settings_for_tenant
from nova.config import Settings
from nova.infra.db import get_db_connection

logger = structlog.get_logger(__name__)


async def flush_outbox(settings: Settings) -> int:
    """Un barrido: envía lo que ya toca, negocio por negocio."""
    async with get_db_connection(settings, register_pgvector=False) as conn:
        await expire_stale(conn)
        await mark_stale_sending(conn, older_than_seconds=settings.outbox_sending_stale_seconds)
        await conn.commit()
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT DISTINCT tenant_id FROM outbox_messages WHERE status = 'pending' "
                "AND (next_attempt_at IS NULL OR next_attempt_at <= now())"
            )
            tenants = [str(row["tenant_id"]) for row in await cur.fetchall()]
        sent = 0
        for tenant_id in tenants:
            adapter = KapsoAdapter(settings_for_tenant(settings, tenant_id))
            results = await dispatch_outbox_batch(
                conn,
                tenant_id=tenant_id,
                adapter=adapter,
                skip_simulated=settings.nova_env == "development",
                commit_each=True,
            )
            await conn.commit()
            sent += sum(r["status"] == "sent" for r in results)
    return sent


def worker_enabled(settings: Settings) -> bool:
    """En desarrollo hay que pedirlo: las pruebas locales no deben escribir a números reales."""
    if not settings.kapso_api_key.get_secret_value().strip():
        return False
    if settings.outbox_worker_seconds is None:
        return settings.nova_env != "development"
    return settings.outbox_worker_seconds > 0


async def run_outbox_worker(settings: Settings) -> None:
    pause = settings.outbox_worker_seconds or 15
    while True:
        try:
            await flush_outbox(settings)
        except Exception as exc:  # noqa: BLE001 - se reintenta en el siguiente barrido
            logger.warning("outbox_flush_failed", error=type(exc).__name__)
        await asyncio.sleep(pause)
