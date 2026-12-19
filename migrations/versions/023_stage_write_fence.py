"""Prevent orphaned experimental checkpoint writes after stage deletion."""

from collections.abc import Sequence

from alembic import op

revision: str = "023_stage_write_fence"
down_revision: str | Sequence[str] | None = "022_checkpoint_stages"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION nova_guard_stage_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.thread_id ~ '^nova-stage-[0-9a-f]{32}$' THEN
                PERFORM 1 FROM turn_checkpoint_stages
                WHERE thread_id = NEW.thread_id FOR KEY SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Checkpoint stage is not registered'
                        USING ERRCODE = '23503';
                END IF;
            END IF;
            RETURN NEW;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION nova_guard_stage_write() CASCADE")
