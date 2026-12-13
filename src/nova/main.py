"""Punto de entrada FastAPI de Nova."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from nova import __version__
from nova.channel.arm_events_router import router as arm_events_router
from nova.channel.webhook_router import router as webhook_router
from nova.config import Settings, get_settings
from nova.ops.ops_router import router as ops_router
from nova.orchestration.turn_service import recover_pending_inbox_conversations

logger = structlog.get_logger(__name__)


async def _startup_recover_pending(settings: Settings) -> None:
    try:
        recovered = await recover_pending_inbox_conversations(settings)
        if recovered:
            logger.info("startup_inbox_recovered", conversations=recovered)
    except Exception as exc:  # noqa: BLE001 - no bloquear arranque si la BD no está lista aún
        logger.warning("startup_inbox_recovery_skipped", error=str(exc))


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construye la aplicación FastAPI. El simulador /sim solo se monta en development."""
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_startup_recover_pending(cfg))
        try:
            yield
        finally:
            if not task.done():
                task.cancel()

    application = FastAPI(
        title="Nova - Agente WhatsApp",
        version=__version__,
        description="Servicio FastAPI + LangGraph para atención y ventas por WhatsApp.",
        lifespan=lifespan,
    )
    application.include_router(webhook_router)
    application.include_router(arm_events_router)
    application.include_router(ops_router)

    if cfg.nova_env == "development":
        from nova.sim.router import router as sim_router

        application.include_router(sim_router)

    @application.get("/health")
    async def health() -> dict[str, str]:
        """Endpoint de salud básico del servicio."""
        live_settings = get_settings()
        return {
            "status": "ok",
            "version": __version__,
            "env": live_settings.nova_env,
            "model_provider": live_settings.model_provider,
        }

    return application


app = create_app()
