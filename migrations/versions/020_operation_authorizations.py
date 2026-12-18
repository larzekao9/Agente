"""Durable authorization and encrypted terminal response for operations."""

from collections.abc import Sequence

from alembic import op

revision: str = "020_operation_authorizations"
down_revision: str | Sequence[str] | None = "019_operation_requests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE external_operation_authorizations (
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            integration_id TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            operation_type TEXT NOT NULL,
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            conversation_id BIGINT NOT NULL REFERENCES conversations(id),
            inbox_id BIGINT NOT NULL REFERENCES inbox_messages(id),
            external_key TEXT NOT NULL,
            request_hash TEXT NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, integration_id, operation_id),
            UNIQUE (tenant_id, integration_id, external_key)
        )
        """
    )
    op.execute("REVOKE ALL ON external_operation_authorizations FROM PUBLIC")
    op.execute("ALTER TABLE external_operation_requests ADD COLUMN sealed_result BYTEA")


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE external_operation_authorizations IN ACCESS EXCLUSIVE MODE;
            LOCK TABLE external_operation_requests IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM external_operation_authorizations)
                OR EXISTS (SELECT 1 FROM external_operation_requests
                           WHERE sealed_result IS NOT NULL) THEN
                RAISE EXCEPTION 'Operation authorizations and results must be retained';
            END IF;
        END $$;
        """
    )
    op.execute("ALTER TABLE external_operation_requests DROP COLUMN sealed_result")
    op.execute("DROP TABLE external_operation_authorizations")
