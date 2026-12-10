"""Punto de entrada FastAPI de Nova."""

from fastapi import FastAPI

from nova import __version__
from nova.channel.webhook_router import router as webhook_router
from nova.config import get_settings
from nova.ops.ops_router import router as ops_router
from nova.ops.panel_router import router as panel_router

app = FastAPI(
    title="Nova - Agente WhatsApp",
    version=__version__,
    description="Servicio FastAPI + LangGraph para atención y ventas por WhatsApp.",
)
app.include_router(webhook_router)
app.include_router(panel_router)
app.include_router(ops_router)


@app.get("/health")
async def health() -> dict[str, str]:
    """Endpoint de salud básico del servicio."""
    settings = get_settings()
    return {
        "status": "ok",
        "version": __version__,
        "env": settings.nova_env,
        "model_provider": settings.model_provider,
    }
