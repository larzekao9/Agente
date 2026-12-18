"""External operation registry, independent of business adapters."""

from collections.abc import Sequence

from alembic import op

revision: str = "018_external_operations"
down_revision: str | Sequence[str] | None = "017_handoff_clock"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE external_operations (
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
            integration_id TEXT NOT NULL,
            action_id TEXT NOT NULL,
            operation_type TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            external_key TEXT NOT NULL,
            request_hash TEXT NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            request_ref TEXT NOT NULL,
            result_ref TEXT,
            status TEXT NOT NULL DEFAULT 'prepared'
                CHECK (status IN ('prepared', 'executing', 'unknown', 'reconciling',
                                  'succeeded', 'rejected', 'manual_review')),
            version BIGINT NOT NULL DEFAULT 0 CHECK (version >= 0),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            lease_until TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, integration_id, operation_id),
            UNIQUE (tenant_id, integration_id, action_id, operation_type),
            UNIQUE (tenant_id, integration_id, external_key),
            CHECK ((status IN ('executing', 'reconciling')) = (lease_until IS NOT NULL)),
            CHECK (status NOT IN ('succeeded', 'rejected') OR result_ref IS NOT NULL)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX ix_external_operations_recovery
        ON external_operations (tenant_id, integration_id, status, lease_until)
        WHERE status IN ('executing', 'unknown', 'reconciling')
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE external_operations IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM external_operations) THEN
                RAISE EXCEPTION 'External operation history must be retained';
            END IF;
        END $$;
        """
    )
    op.execute("DROP TABLE external_operations")
