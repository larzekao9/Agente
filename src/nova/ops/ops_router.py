"""Capa 7: Endpoints de observabilidad, trazas, tablero de costo e interruptor de emergencia."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from nova.channel.delivery import delivery_metrics
from nova.channel.inbox_state import inbox_metrics
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.memory.metrics import memory_metrics
from nova.ops.auth import PanelActor, PanelAuthorizationError, require_panel_actor
from nova.ops.degradation import DegradationMode
from nova.ops.observability import (
    get_cost_and_ops_summary,
    reconstruct_turn_trace,
    set_emergency_mode,
)
from nova.ops.step_metrics import step_metrics

router = APIRouter(prefix="/ops", tags=["ops"])


class EmergencySwitchRequest(BaseModel):
    """Cuerpo para activar/cambiar el modo del interruptor de emergencia."""

    mode: DegradationMode
    reason: str = ""


@router.get("/metrics")
async def ops_metrics(
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Devuelve el tablero de costo (tokens + WhatsApp) y métricas operativas."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        summary = await get_cost_and_ops_summary(conn, tenant_id=actor.tenant_id)
        summary["entrega"] = await delivery_metrics(conn, tenant_id=actor.tenant_id)
        summary["entrada"] = await inbox_metrics(conn, tenant_id=actor.tenant_id)
        summary["partes"] = await step_metrics(conn, tenant_id=actor.tenant_id)
        summary["memoria"] = await memory_metrics(conn, tenant_id=actor.tenant_id)
    return {"tenant_id": actor.tenant_id, "metrics": summary}


@router.get("/traces/{trace_id}")
async def get_trace(
    trace_id: str,
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Reconstruye la traza completa de un turno específico (RF-09)."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        trace = await reconstruct_turn_trace(conn, tenant_id=actor.tenant_id, trace_id=trace_id)
    if trace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trace not found")
    return {"trace": trace}


@router.post("/emergency-switch")
async def emergency_switch(
    body: EmergencySwitchRequest,
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Cambia el modo de degradación en vivo con verificación de rol y auditoría."""
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            new_mode = await set_emergency_mode(
                conn,
                tenant_id=actor.tenant_id,
                mode=body.mode,
                actor_username=actor.username,
                actor_role=actor.role,
                reason=body.reason,
            )
            await conn.commit()
            return {
                "tenant_id": actor.tenant_id,
                "degradation_mode": new_mode.value,
                "updated_by": actor.username,
            }
        except PanelAuthorizationError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
