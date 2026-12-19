"""Durable conversation generation for staged turn fencing."""

from collections.abc import Sequence

from alembic import op

revision: str = "021_turn_generation"
down_revision: str | Sequence[str] | None = "020_operation_authorizations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE conversations ADD COLUMN turn_generation BIGINT NOT NULL DEFAULT 0
            CHECK (turn_generation >= 0)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE conversations IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM conversations WHERE turn_generation > 0) THEN
                RAISE EXCEPTION 'Turn generations must be retained';
            END IF;
        END $$;
        """
    )
    op.execute("ALTER TABLE conversations DROP COLUMN turn_generation")
