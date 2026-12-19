"""Register ownership of experimental checkpoint stages."""

from collections.abc import Sequence

from alembic import op

revision: str = "022_checkpoint_stages"
down_revision: str | Sequence[str] | None = "021_turn_generation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE turn_checkpoint_stages (
            tenant_id TEXT NOT NULL,
            conversation_id BIGINT NOT NULL REFERENCES conversations(id),
            generation BIGINT NOT NULL CHECK (generation > 0),
            thread_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, conversation_id, generation)
        )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE turn_checkpoint_stages IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM turn_checkpoint_stages) THEN
                RAISE EXCEPTION 'Checkpoint stages must be cleaned before downgrade';
            END IF;
        END $$;
        """
    )
    op.execute("DROP TABLE turn_checkpoint_stages")
