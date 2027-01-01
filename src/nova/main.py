"""Punto de entrada FastAPI de Nova."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from nova import __version__
from nova.channel.arm_events_router import router as arm_events_router
from nova.channel.arm_inbox_router import router as arm_inbox_router
from nova.channel.arm_plataforma_router import router as arm_plataforma_router
from nova.channel.negocios import RegistroNoCargadoError
from nova.channel.negocios import recargar as recargar_negocios
from nova.channel.outbox_worker import run_outbox_worker, worker_enabled
from nova.channel.recuperar import recuperar_habilitado, run_recuperar
from nova.channel.seguimiento import run_seguimiento, seguimiento_habilitado
from nova.channel.webhook_router import router as webhook_router
from nova.config import Settings, get_settings
from nova.infra.db import abrir_pool, cerrar_pool, get_db_connection
from nova.memory.long_term import purge_expired
from nova.ops.ops_router import router as ops_router
from nova.ops.salud_ia import ia_caida
from nova.orchestration.turn_service import rescatar_pendientes

logger = structlog.get_logger(__name__)


async def _rescatar(settings: Settings) -> None:
    """Al arrancar y cada poco: nadie se queda sin respuesta por una falla pasajera."""
    intentos: dict[tuple[str, int], int] = {}
    while True:
        try:
            await rescatar_pendientes(settings, intentos)
        except Exception as exc:  # noqa: BLE001 - se reintenta en la siguiente vuelta
            logger.warning("rescate_fallo", error=str(exc)[:200])
        if settings.recuperar_cada_segundos <= 0:
            return
        await asyncio.sleep(settings.recuperar_cada_segundos)


async def _recargar_negocios_periodico(settings: Settings) -> None:
    """Recarga ajustes, canales y pausa general cada 15 s; un fallo conserva el anterior."""
    while True:
        await asyncio.sleep(15)
        try:
            await recargar_negocios(settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("recarga_negocios_fallo", error=str(exc)[:200])


async def _expire_memory(settings: Settings) -> None:
    """Una vez al día borra lo que superó el plazo de conservación."""
    while True:
        try:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                deleted = await purge_expired(conn, keep_days=settings.memory_retention_days)
                await conn.commit()
            if any(deleted.values()):
                logger.info("memory_expired", **deleted)
        except Exception as exc:  # noqa: BLE001 - se reintenta mañana
            logger.warning("memory_expiry_failed", error=str(exc))
        await asyncio.sleep(24 * 60 * 60)


def missing_secrets(cfg: Settings) -> list[str]:
    """Fuera de desarrollo no se arranca sin las claves que protegen cada puerta."""
    if cfg.nova_env == "development":
        return []
    required = {
        "KAPSO_API_KEY": cfg.kapso_api_key,
        "KAPSO_WEBHOOK_SECRET": cfg.kapso_webhook_secret,
        "ARM_EVENTS_SECRET": cfg.arm_events_secret,
        "ANTHROPIC_API_KEY": cfg.anthropic_api_key,
    }
    missing = [name for name, value in required.items() if not value.get_secret_value()]
    if not cfg.nova_url_publica.strip():
        missing.append("NOVA_URL_PUBLICA")
    return missing


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construye la aplicación FastAPI. El simulador /sim solo se monta en development."""
    cfg = settings or get_settings()
    if cfg.nova_env == "production" and cfg.memoria_vectorial:
        raise RuntimeError("Producción no usa Ollama; quita MEMORIA_VECTORIAL o ponla en false.")
    if missing := missing_secrets(cfg):
        names = ", ".join(missing)
        raise RuntimeError(f"Faltan variables obligatorias fuera de desarrollo: {names}")
    development = cfg.nova_env == "development"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await abrir_pool(cfg)
        try:
            await recargar_negocios(cfg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("recarga_negocios_inicio_fallo", error=str(exc)[:200])
        recarga = asyncio.create_task(_recargar_negocios_periodico(cfg))
        task = asyncio.create_task(_rescatar(cfg))
        expiry = asyncio.create_task(_expire_memory(cfg))
        outbox = asyncio.create_task(run_outbox_worker(cfg)) if worker_enabled(cfg) else None
        recuperar = asyncio.create_task(run_recuperar(cfg)) if recuperar_habilitado(cfg) else None
        seguimiento = (
            asyncio.create_task(run_seguimiento(cfg)) if seguimiento_habilitado(cfg) else None
        )
        try:
            yield
        finally:
            recarga.cancel()
            if seguimiento:
                seguimiento.cancel()
            expiry.cancel()
            if outbox:
                outbox.cancel()
            if recuperar:
                recuperar.cancel()
            if not task.done():
                task.cancel()
            await cerrar_pool()

    application = FastAPI(
        title="Nova - Agente WhatsApp",
        version=__version__,
        description="Servicio FastAPI con herramientas para atención y ventas por WhatsApp.",
        lifespan=lifespan,
        # La documentación interactiva no se publica fuera de desarrollo.
        docs_url="/docs" if development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if development else None,
    )

    @application.exception_handler(RegistroNoCargadoError)
    async def negocios_sin_leer(_request: Request, exc: RegistroNoCargadoError) -> JSONResponse:
        """503: Kapso y el ARM reintentan solos cuando la base vuelve."""
        logger.warning("peticion_sin_negocios_cargados", error=str(exc.__cause__)[:200])
        return JSONResponse({"detail": str(exc)}, status_code=503)

    application.include_router(webhook_router)
    application.include_router(arm_events_router)
    application.include_router(arm_inbox_router)
    application.include_router(arm_plataforma_router)
    application.include_router(ops_router)

    if development:
        from nova.sim.router import router as sim_router

        application.include_router(sim_router)

    @application.get("/health")
    async def health() -> dict[str, str]:
        """Endpoint de salud básico del servicio."""
        live_settings = get_settings()
        base = "ok"
        try:
            async with (
                asyncio.timeout(2.0),
                get_db_connection(live_settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute("SELECT 1")
        except Exception:  # noqa: BLE001
            base = "caida"
        return {
            "status": "ok",
            "version": __version__,
            "env": live_settings.nova_env,
            "ia": "caida" if ia_caida() else "ok",
            "base": base,
        }

    return application


app = create_app()
