"""Store protected original requests separately from operation metadata."""

from collections.abc import Sequence

from alembic import op

revision: str = "019_operation_requests"
down_revision: str | Sequence[str] | None = "018_external_operations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE external_operation_requests (
            tenant_id TEXT NOT NULL,
            integration_id TEXT NOT NULL,
            operation_id TEXT NOT NULL,
            sealed_payload BYTEA NOT NULL CHECK (octet_length(sealed_payload) > 0),
            PRIMARY KEY (tenant_id, integration_id, operation_id),
            FOREIGN KEY (tenant_id, integration_id, operation_id)
                REFERENCES external_operations (tenant_id, integration_id, operation_id)
        )
        """
    )
    op.execute("REVOKE ALL ON external_operation_requests FROM PUBLIC")


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE external_operation_requests IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM external_operation_requests) THEN
                RAISE EXCEPTION 'Protected operation requests must be retained';
            END IF;
        END $$;
        """
    )
    op.execute("DROP TABLE external_operation_requests")
