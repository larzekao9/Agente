"""Fase 7: Trazas por turno, tablero de costo, interruptor de emergencia y alertas.

Revision ID: 006_phase7_observability_and_ops
Revises: 005_phase5_payments_and_panel
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "006_phase7_observability_and_ops"
down_revision: str | Sequence[str] | None = "005_phase5_payments_and_panel"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Trazas completas por turno para reconstruir cada decisión (RF-09)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS turn_traces (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            trace_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            customer_id TEXT NOT NULL,
            turn_number INTEGER NOT NULL DEFAULT 1,
            route TEXT NOT NULL,
            route_source TEXT NOT NULL,
            route_reason TEXT NOT NULL DEFAULT '',
            model_tier TEXT NOT NULL DEFAULT 'small',
            model_used TEXT NOT NULL,
            used_fallback BOOLEAN NOT NULL DEFAULT FALSE,
            prompt_fingerprint TEXT NOT NULL DEFAULT '',
            degradation_mode TEXT NOT NULL DEFAULT 'normal',
            handoff_requested BOOLEAN NOT NULL DEFAULT FALSE,
            guardrail_flags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_token_cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
            whatsapp_billable_messages INTEGER NOT NULL DEFAULT 0,
            estimated_wa_cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            input_masked TEXT NOT NULL DEFAULT '',
            output_masked TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_turn_traces_tenant_trace_id UNIQUE (tenant_id, trace_id)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_turn_traces_tenant_conv
        ON turn_traces (tenant_id, conversation_id, created_at DESC)
        """
    )

    # 2. Interruptor de emergencia y modo de degradación persistido por inquilino (§9)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS runtime_controls (
            tenant_id TEXT PRIMARY KEY REFERENCES tenants(tenant_id),
            degradation_mode TEXT NOT NULL DEFAULT 'normal'
                CHECK (degradation_mode IN ('normal', 'read_only', 'no_llm', 'human_only', 'off')),
            updated_by TEXT NOT NULL DEFAULT 'system',
            reason TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 3. Alertas operativas (webhook pausado, fallbacks, SLA vencido, etc.)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS operational_alerts (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            severity TEXT NOT NULL CHECK (severity IN ('warning', 'critical')),
            alert_type TEXT NOT NULL,
            message TEXT NOT NULL,
            details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            acknowledged BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_operational_alerts_open
        ON operational_alerts (tenant_id, acknowledged, created_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS operational_alerts")
    op.execute("DROP TABLE IF EXISTS runtime_controls")
    op.execute("DROP TABLE IF EXISTS turn_traces")
