"""Harden stage write fence prefix check and add sweeper index."""

from collections.abc import Sequence

from alembic import op

revision: str = "024_stage_fence_hardening"
down_revision: str | Sequence[str] | None = "023_stage_write_fence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Match every nova-stage-* thread_id (not only 32-hex) so no alternate
    # suffix can bypass the stage ownership fence.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION nova_guard_stage_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.thread_id LIKE 'nova-stage-%' THEN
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
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_turn_checkpoint_stages_created_at
            ON turn_checkpoint_stages (created_at)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM turn_checkpoint_stages
                WHERE thread_id LIKE 'nova-stage-%'
                  AND thread_id !~ '^nova-stage-[0-9a-f]{32}$'
            ) THEN
                RAISE EXCEPTION 'Non-standard stage thread_id rows exist';
            END IF;
        END $$;
        """
    )
    op.execute("DROP INDEX IF EXISTS idx_turn_checkpoint_stages_created_at")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION nova_guard_stage_write() RETURNS trigger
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
