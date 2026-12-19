"""Add monotonic customer privacy fencing and tenant-scoped checkpoint ownership."""

from collections.abc import Sequence

from alembic import op

revision: str = "025_privacy_fence_stage"
down_revision: str | Sequence[str] | None = "024_stage_fence_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM conversations c
                JOIN customers cu ON cu.id = c.customer_id
                WHERE c.tenant_id <> cu.tenant_id
            ) THEN
                RAISE EXCEPTION 'Conversations with cross-tenant customers must be repaired';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM turn_checkpoint_stages s
                JOIN conversations c ON c.id = s.conversation_id
                WHERE s.tenant_id <> c.tenant_id
            ) THEN
                RAISE EXCEPTION 'Cross-tenant checkpoint stages must be repaired';
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        ALTER TABLE customers
            ADD COLUMN privacy_version BIGINT NOT NULL DEFAULT 0
                CHECK (privacy_version >= 0)
        """
    )
    op.execute("CREATE UNIQUE INDEX uq_customers_tenant_id ON customers (tenant_id, id)")
    op.execute("CREATE UNIQUE INDEX uq_conversations_tenant_id ON conversations (tenant_id, id)")
    op.execute(
        """
        ALTER TABLE conversations
            ADD CONSTRAINT fk_conversations_tenant_customer
            FOREIGN KEY (tenant_id, customer_id)
            REFERENCES customers (tenant_id, id)
        """
    )
    op.execute(
        """
        ALTER TABLE turn_checkpoint_stages
            ADD COLUMN privacy_version BIGINT NOT NULL DEFAULT 0
                CHECK (privacy_version >= 0)
        """
    )
    op.execute(
        "ALTER TABLE turn_checkpoint_stages "
        "DROP CONSTRAINT turn_checkpoint_stages_conversation_id_fkey"
    )
    op.execute(
        """
        ALTER TABLE turn_checkpoint_stages
            ADD CONSTRAINT fk_checkpoint_stages_tenant_conversation
            FOREIGN KEY (tenant_id, conversation_id)
            REFERENCES conversations (tenant_id, id)
            ON DELETE CASCADE
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION nova_guard_stage_write() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.thread_id LIKE 'nova-stage-%' THEN
                PERFORM 1
                FROM turn_checkpoint_stages s
                JOIN conversations c
                  ON c.tenant_id = s.tenant_id AND c.id = s.conversation_id
                JOIN customers cu
                  ON cu.tenant_id = c.tenant_id AND cu.id = c.customer_id
                WHERE s.thread_id = NEW.thread_id
                  AND s.privacy_version = cu.privacy_version
                FOR KEY SHARE OF s;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Checkpoint stage is unregistered or stale'
                        USING ERRCODE = '23503';
                END IF;
            END IF;
            RETURN NEW;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM customers WHERE privacy_version > 0) THEN
                RAISE EXCEPTION 'Customer privacy versions must be retained';
            END IF;
            IF EXISTS (SELECT 1 FROM turn_checkpoint_stages) THEN
                RAISE EXCEPTION 'Checkpoint stages must be drained before downgrade';
            END IF;
        END $$;
        """
    )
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
        "ALTER TABLE turn_checkpoint_stages "
        "DROP CONSTRAINT fk_checkpoint_stages_tenant_conversation"
    )
    op.execute("ALTER TABLE turn_checkpoint_stages DROP COLUMN privacy_version")
    op.execute(
        "ALTER TABLE turn_checkpoint_stages "
        "ADD CONSTRAINT turn_checkpoint_stages_conversation_id_fkey "
        "FOREIGN KEY (conversation_id) REFERENCES conversations(id)"
    )
    op.execute("ALTER TABLE conversations DROP CONSTRAINT fk_conversations_tenant_customer")
    op.execute("DROP INDEX uq_conversations_tenant_id")
    op.execute("DROP INDEX uq_customers_tenant_id")
    op.execute("ALTER TABLE customers DROP COLUMN privacy_version")
