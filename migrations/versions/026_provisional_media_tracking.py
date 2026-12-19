"""Track temporary media objects until their turn is durably published."""

from collections.abc import Sequence

from alembic import op

revision: str = "026_provisional_media"
down_revision: str | Sequence[str] | None = "025_privacy_fence_stage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE provisional_media_files (
            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            storage_backend TEXT NOT NULL,
            storage_key TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            lease_expires_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, storage_backend, storage_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_provisional_media_files_created
            ON provisional_media_files (created_at, tenant_id)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM provisional_media_files) THEN
                RAISE EXCEPTION 'Provisional media tracking must be resolved before downgrade';
            END IF;
        END $$;
        """
    )
    op.execute("DROP INDEX idx_provisional_media_files_created")
    op.execute("DROP TABLE provisional_media_files")
