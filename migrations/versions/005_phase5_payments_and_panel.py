"""Fase 5: Pagos manuales, comprobantes con operación única, reembolsos, panel y auditoría.

Revision ID: 005_phase5_payments_and_panel
Revises: 004_phase4_orders_and_delivery
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "005_phase5_payments_and_panel"
down_revision: str | Sequence[str] | None = "004_phase4_orders_and_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Métodos de pago manuales como configuración en BD (§10b regla 2)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_methods (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            method_code TEXT NOT NULL,
            display_name TEXT NOT NULL,
            account_holder TEXT NOT NULL,
            account_number TEXT NOT NULL,
            instructions TEXT NOT NULL DEFAULT '',
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_payment_methods_tenant_code UNIQUE (tenant_id, method_code)
        )
        """
    )

    # 2. Comprobantes de pago registrados por Nova para revisión humana (§7)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_receipts (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_id BIGINT NOT NULL REFERENCES orders(id),
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            media_file_id BIGINT REFERENCES media_files(id),
            payment_method_code TEXT,
            operation_number TEXT,
            extracted_amount_cents INTEGER,
            extracted_currency TEXT NOT NULL DEFAULT 'USD',
            extracted_recipient TEXT,
            extracted_payer TEXT,
            extracted_date TIMESTAMPTZ,
            extracted_raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            discrepancies_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            validation_status TEXT NOT NULL DEFAULT 'flagged'
                CHECK (validation_status IN ('valid_for_review', 'flagged', 'duplicate_rejected')),
            review_status TEXT NOT NULL DEFAULT 'pending_review'
                CHECK (review_status IN ('pending_review', 'approved', 'rejected', 'escalated')),
            sla_due_at TIMESTAMPTZ NOT NULL,
            reminder_sent_at TIMESTAMPTZ,
            escalated_at TIMESTAMPTZ,
            reviewed_by TEXT,
            reviewed_at TIMESTAMPTZ,
            review_notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # Restricción única obligatoria (§7): ningún número de operación puede reutilizarse
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_tenant_op_number
        ON payment_receipts (tenant_id, operation_number)
        WHERE operation_number IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_payment_receipts_review_sla
        ON payment_receipts (tenant_id, review_status, sla_due_at)
        """
    )

    # 3. Solicitudes de reembolso (H3: Nova solo solicita; humano aprueba y ejecuta)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS refund_requests (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            order_id BIGINT NOT NULL REFERENCES orders(id),
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            requested_amount_cents INTEGER NOT NULL CHECK (requested_amount_cents > 0),
            policy_limit_cents INTEGER NOT NULL DEFAULT 5000,
            within_policy_limit BOOLEAN NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending_human_review'
                CHECK (status IN ('pending_human_review', 'approved', 'rejected')),
            reviewed_by TEXT,
            reviewed_at TIMESTAMPTZ,
            review_notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # 4. Usuarios y roles del panel humano (H5, D4)
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS panel_users (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            username TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('approver', 'supervisor', 'viewer')),
            api_token_sha256 TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_panel_users_tenant_username UNIQUE (tenant_id, username),
            CONSTRAINT uq_panel_users_token_hash UNIQUE (api_token_sha256)
        )
        """
    )

    # 5. Registro inmutable de auditoría de decisiones humanas
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id BIGSERIAL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            actor_username TEXT NOT NULL,
            actor_role TEXT NOT NULL,
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_resource
        ON audit_logs (tenant_id, resource_type, resource_id, created_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit_logs")
    op.execute("DROP TABLE IF EXISTS panel_users")
    op.execute("DROP TABLE IF EXISTS refund_requests")
    op.execute("DROP TABLE IF EXISTS payment_receipts")
    op.execute("DROP TABLE IF EXISTS payment_methods")
