"""Capa 7: Trazas por turno (RF-09), modelo de costo (H9), alertas e interruptor de emergencia."""

import json
import uuid
from decimal import Decimal
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field

from nova.ops.auth import APPROVAL_ALLOWED_ROLES, PanelAuthorizationError
from nova.ops.degradation import DegradationMode
from nova.security.pii import mask_pii

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
AlertSeverity = Literal["warning", "critical"]

# Modelo de costo referencial (H9: mensajes de servicio WhatsApp facturables tras 1000 gratis/mes)
DEFAULT_WA_SERVICE_MSG_COST_USD = Decimal("0.005000")
DEFAULT_INPUT_TOKEN_COST_PER_1K_USD = Decimal("0.000200")
DEFAULT_OUTPUT_TOKEN_COST_PER_1K_USD = Decimal("0.000600")


class TurnTraceInput(BaseModel):
    """Datos estructurados de un turno para persistencia y reconstrucción exacta."""

    trace_id: str = Field(default_factory=lambda: f"tr_{uuid.uuid4().hex[:16]}")
    tenant_id: str
    conversation_id: str
    customer_id: str
    turn_number: int = 1
    route: str
    route_source: str
    route_reason: str = ""
    model_tier: str = "small"
    model_used: str
    used_fallback: bool = False
    prompt_fingerprint: str = ""
    degradation_mode: str = "normal"
    handoff_requested: bool = False
    guardrail_flags: list[str] = Field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    whatsapp_billable_messages: int = 1
    latency_ms: int = 0
    raw_input: str = ""
    raw_output: str = ""
    steps: list[dict[str, Any]] = Field(default_factory=list)


def estimate_turn_costs(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    whatsapp_billable_messages: int,
    is_local_model: bool = True,
) -> tuple[Decimal, Decimal]:
    """Calcula el costo estimado en tokens y en mensajes de WhatsApp (H9)."""
    if is_local_model:
        token_cost = Decimal("0.000000")
    else:
        token_cost = (
            (Decimal(prompt_tokens) / Decimal(1000)) * DEFAULT_INPUT_TOKEN_COST_PER_1K_USD
            + (Decimal(completion_tokens) / Decimal(1000)) * DEFAULT_OUTPUT_TOKEN_COST_PER_1K_USD
        ).quantize(Decimal("0.000001"))

    wa_cost = (Decimal(whatsapp_billable_messages) * DEFAULT_WA_SERVICE_MSG_COST_USD).quantize(
        Decimal("0.000001")
    )
    return token_cost, wa_cost


async def record_turn_trace(
    conn: AsyncConn,
    trace: TurnTraceInput,
    *,
    is_local_model: bool = True,
) -> str:
    """Persiste la traza completa del turno con entrada/salida enmascaradas (PII-safe)."""
    token_cost, wa_cost = estimate_turn_costs(
        prompt_tokens=trace.prompt_tokens,
        completion_tokens=trace.completion_tokens,
        whatsapp_billable_messages=trace.whatsapp_billable_messages,
        is_local_model=is_local_model,
    )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO turn_traces (
                tenant_id, trace_id, conversation_id, customer_id, turn_number,
                route, route_source, route_reason, model_tier, model_used,
                used_fallback, prompt_fingerprint, degradation_mode,
                handoff_requested, guardrail_flags_json,
                prompt_tokens, completion_tokens, estimated_token_cost_usd,
                whatsapp_billable_messages, estimated_wa_cost_usd,
                latency_ms, input_masked, output_masked, steps_json
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s::jsonb,
                %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
            )
            """,
            (
                trace.tenant_id,
                trace.trace_id,
                trace.conversation_id,
                trace.customer_id,
                trace.turn_number,
                trace.route,
                trace.route_source,
                trace.route_reason,
                trace.model_tier,
                trace.model_used,
                trace.used_fallback,
                trace.prompt_fingerprint,
                trace.degradation_mode,
                trace.handoff_requested,
                json.dumps(trace.guardrail_flags),
                trace.prompt_tokens,
                trace.completion_tokens,
                token_cost,
                trace.whatsapp_billable_messages,
                wa_cost,
                trace.latency_ms,
                mask_pii(trace.raw_input)[:2000],
                mask_pii(trace.raw_output)[:2000],
                json.dumps(trace.steps),
            ),
        )
    return trace.trace_id


async def reconstruct_turn_trace(
    conn: AsyncConn,
    *,
    tenant_id: str,
    trace_id: str,
) -> dict[str, Any] | None:
    """Reconstruye todas las decisiones, modelos, flags y costos de un turno."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT * FROM turn_traces
            WHERE tenant_id = %s AND trace_id = %s
            """,
            (tenant_id, trace_id),
        )
        row = await cur.fetchone()
    return dict(row) if row is not None else None


async def get_cost_and_ops_summary(
    conn: AsyncConn,
    *,
    tenant_id: str,
) -> dict[str, Any]:
    """Agrega métricas operativas y tablero de costo (tokens + mensajes WhatsApp)."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
                COUNT(*)::int AS total_turns,
                COALESCE(SUM(CASE WHEN used_fallback THEN 1 ELSE 0 END), 0)::int AS fallback_turns,
                COALESCE(SUM(CASE WHEN handoff_requested THEN 1 ELSE 0 END), 0)::int AS handoffs,
                COALESCE(
                    SUM(CASE WHEN route_source = 'input_guardrail' THEN 1 ELSE 0 END), 0
                )::int AS guardrail_blocks,
                COALESCE(SUM(prompt_tokens), 0)::bigint AS total_prompt_tokens,
                COALESCE(SUM(completion_tokens), 0)::bigint AS total_completion_tokens,
                COALESCE(SUM(estimated_token_cost_usd), 0)::float AS total_token_cost_usd,
                COALESCE(SUM(whatsapp_billable_messages), 0)::bigint AS total_wa_messages,
                COALESCE(SUM(estimated_wa_cost_usd), 0)::float AS total_wa_cost_usd,
                COALESCE(AVG(latency_ms), 0)::float AS avg_latency_ms
            FROM turn_traces
            WHERE tenant_id = %s
            """,
            (tenant_id,),
        )
        metrics = dict(await cur.fetchone() or {})

        await cur.execute(
            """
            SELECT COUNT(*)::int AS open_alerts
            FROM operational_alerts
            WHERE tenant_id = %s AND acknowledged = FALSE
            """,
            (tenant_id,),
        )
        alerts_row = await cur.fetchone()
        metrics["open_alerts"] = int(alerts_row["open_alerts"]) if alerts_row else 0

    mode = await get_emergency_mode(conn, tenant_id=tenant_id)
    metrics["degradation_mode"] = mode.value
    return metrics


async def get_emergency_mode(conn: AsyncConn, *, tenant_id: str) -> DegradationMode:
    """Lee el modo del interruptor de emergencia persistido para el inquilino."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT degradation_mode FROM runtime_controls WHERE tenant_id = %s",
            (tenant_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return DegradationMode.NORMAL
    return DegradationMode(str(row["degradation_mode"]))


async def set_emergency_mode(
    conn: AsyncConn,
    *,
    tenant_id: str,
    mode: DegradationMode,
    actor_username: str,
    actor_role: str,
    reason: str = "",
) -> DegradationMode:
    """Activa o desactiva el interruptor de emergencia con control de rol y auditoría."""
    if actor_role not in APPROVAL_ALLOWED_ROLES:
        raise PanelAuthorizationError(
            f"El rol '{actor_role}' no tiene permisos para accionar el interruptor de emergencia"
        )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO runtime_controls (tenant_id, degradation_mode, updated_by, reason)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (tenant_id)
            DO UPDATE SET
                degradation_mode = EXCLUDED.degradation_mode,
                updated_by = EXCLUDED.updated_by,
                reason = EXCLUDED.reason,
                updated_at = NOW()
            """,
            (tenant_id, mode.value, actor_username, reason),
        )
        await cur.execute(
            """
            INSERT INTO audit_logs (
                tenant_id, actor_username, actor_role, action,
                resource_type, resource_id, details_json
            )
            VALUES (%s, %s, %s, 'set_emergency_mode', 'runtime_controls', %s, %s::jsonb)
            """,
            (
                tenant_id,
                actor_username,
                actor_role,
                tenant_id,
                json.dumps({"degradation_mode": mode.value, "reason": reason}),
            ),
        )
    return mode


async def emit_operational_alert(
    conn: AsyncConn,
    *,
    tenant_id: str,
    severity: AlertSeverity,
    alert_type: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> int:
    """Registra una alerta operativa estructurada (webhook pausado, fallos repetidos, SLA)."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO operational_alerts (
                tenant_id, severity, alert_type, message, details_json
            )
            VALUES (%s, %s, %s, %s, %s::jsonb)
            RETURNING id
            """,
            (tenant_id, severity, alert_type, message, json.dumps(details or {})),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row["id"])
