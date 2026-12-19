"""Punto de entrada FastAPI de Nova."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from functools import partial

import structlog
from fastapi import FastAPI
from pydantic import SecretStr

from nova import __version__
from nova.arm.client import ArmRecoveryAdapter
from nova.channel.arm_events_router import router as arm_events_router
from nova.channel.outbox_worker import run_outbox_worker, worker_enabled
from nova.channel.tenants import arm_key_for_tenant, numbers
from nova.channel.webhook_router import router as webhook_router
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.infra.responses_client import is_local_url
from nova.memory.long_term import purge_expired
from nova.operations.protection import configured_protector
from nova.operations.service import recovery_loop
from nova.operations.worker import recover_batch
from nova.ops.ops_router import router as ops_router
from nova.orchestration.turn_service import (
    inbox_worker_enabled,
    recover_pending_inbox_conversations,
    run_inbox_worker,
)

logger = structlog.get_logger(__name__)


async def _startup_recover_pending(settings: Settings) -> None:
    try:
        recovered = await recover_pending_inbox_conversations(settings)
        if recovered:
            logger.info("startup_inbox_recovered", conversations=recovered)
    except Exception as exc:  # noqa: BLE001 - no bloquear arranque si la BD no está lista aún
        logger.warning("startup_inbox_recovery_skipped", error=str(exc))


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
    }
    if cfg.arm_enabled:
        required["ARM_API_KEY"] = cfg.arm_api_key
        required["ARM_EVENTS_SECRET"] = cfg.arm_events_secret
        required["OPERATION_KEYS"] = cfg.operation_keys
        required["OPERATION_ACTIVE_KEY"] = cfg.operation_active_key
    if cfg.model_provider in ("hosted", "responses"):
        if not (cfg.model_provider == "responses" and is_local_url(cfg.hosted_base_url)):
            required["HOSTED_API_KEY"] = cfg.hosted_api_key
        required["HOSTED_BASE_URL"] = SecretStr(cfg.hosted_base_url)
        required["HOSTED_MODEL"] = SecretStr(cfg.hosted_model)
    return [name for name, value in required.items() if not value.get_secret_value()]


def create_app(
    settings: Settings | None = None,
    *,
    recovery_batches: Sequence[Callable[[], Awaitable[int]]] = (),
) -> FastAPI:
    """Construye la aplicación FastAPI. El simulador /sim solo se monta en development."""
    cfg = settings or get_settings()
    if missing := missing_secrets(cfg):
        names = ", ".join(missing)
        raise RuntimeError(f"Faltan variables obligatorias fuera de desarrollo: {names}")
    development = cfg.nova_env == "development"
    tenants = {cfg.nova_default_tenant_id, *(entry.tenant_id for entry in numbers(cfg).values())}
    if not development and any(arm_key_for_tenant(cfg, tenant) for tenant in tenants):
        configured_protector(cfg.operation_keys, cfg.operation_active_key)
    batches = list(recovery_batches)
    for tenant in sorted(tenants):
        if arm_key_for_tenant(cfg, tenant):
            batches.append(
                partial(recover_batch, tenant, "arm", ArmRecoveryAdapter(), settings=cfg)
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Con el worker continuo, el primer barrido ya recupera lo pendiente.
        inbox = asyncio.create_task(run_inbox_worker(cfg)) if inbox_worker_enabled(cfg) else None
        task = asyncio.create_task(_startup_recover_pending(cfg)) if inbox is None else None
        expiry = asyncio.create_task(_expire_memory(cfg))
        outbox = asyncio.create_task(run_outbox_worker(cfg)) if worker_enabled(cfg) else None
        recovery_stop = asyncio.Event()
        recovery = asyncio.create_task(recovery_loop(batches, recovery_stop)) if batches else None
        try:
            yield
        finally:
            recovery_stop.set()
            if recovery is not None:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            expiry.cancel()
            if outbox:
                outbox.cancel()
            if inbox:
                inbox.cancel()
            if task and not task.done():
                task.cancel()

    application = FastAPI(
        title="Nova - Agente WhatsApp",
        version=__version__,
        description="Servicio FastAPI + LangGraph para atención y ventas por WhatsApp.",
        lifespan=lifespan,
        # La documentación interactiva no se publica fuera de desarrollo.
        docs_url="/docs" if development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if development else None,
    )
    application.state.explicit_settings = settings
    application.include_router(webhook_router)
    if cfg.arm_enabled:
        application.include_router(arm_events_router)
    application.include_router(ops_router)

    if development and cfg.arm_enabled:
        from nova.sim.router import router as sim_router

        application.include_router(sim_router)

    @application.get("/health")
    async def health() -> dict[str, str]:
        """Endpoint de salud básico del servicio."""
        live_settings = settings or get_settings()
        return {
            "status": "ok",
            "version": __version__,
            "env": live_settings.nova_env,
            "model_provider": live_settings.model_provider,
            # Para no mezclar mediciones hechas con un modelo local y con el router.
            "model_endpoint": "local"
            if live_settings.model_provider == "ollama"
            or is_local_url(live_settings.hosted_base_url)
            else "external",
        }

    return application


app = create_app()
