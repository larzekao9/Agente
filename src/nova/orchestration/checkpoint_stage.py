"""Experimental checkpoint staging using the pinned PostgreSQL saver schema.

Not wired into runtime. Caller must fence publication and own its transaction.
"""

from typing import Any
from uuid import uuid4

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from nova.orchestration.graph import make_thread_id
from nova.orchestration.turn_fence import owns_live_claim
from nova.orchestration.turn_lock import acquire_conversation_turn_lock


def staging_thread_id() -> str:
    """Disjoint from canonical tenant:conversation thread identifiers."""
    return "nova-stage-" + uuid4().hex


async def copy_checkpoint_thread(conn: Any, *, source: str, target: str) -> None:
    """Copy complete history, including blobs and pending writes, into an empty thread."""
    if source == target:
        raise ValueError("Checkpoint source and target must differ")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO checkpoints
                (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type,
                 checkpoint, metadata)
            SELECT %s, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type,
                   checkpoint, metadata
            FROM checkpoints WHERE thread_id = %s
            """,
            (target, source),
        )
        await cur.execute(
            """
            INSERT INTO checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob)
            SELECT %s, checkpoint_ns, channel, version, type, blob
            FROM checkpoint_blobs WHERE thread_id = %s
            """,
            (target, source),
        )
        await cur.execute(
            """
            INSERT INTO checkpoint_writes
                (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob,
                 task_path)
            SELECT %s, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob, task_path
            FROM checkpoint_writes WHERE thread_id = %s
            """,
            (target, source),
        )


async def publish_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    message_ids: list[int],
    staged: str,
) -> bool:
    """Experimental publication primitive; caller must commit with inbox/outbox.

    The stage must be registered to this exact attempt. Runtime cleanup and
    privacy integration are required before adoption.
    """
    canonical = make_thread_id(tenant_id, conversation_id)
    if not staged.startswith("nova-stage-") or staged == canonical:
        raise ValueError("Invalid staging thread")
    if not await owns_live_claim(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        generation=generation,
        message_ids=message_ids,
    ):
        return False
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT 1 FROM turn_checkpoint_stages
            WHERE tenant_id = %s AND conversation_id = %s AND generation = %s
              AND thread_id = %s
            FOR UPDATE
            """,
            (tenant_id, conversation_id, generation, staged),
        )
        if await cur.fetchone() is None:
            return False
        await cur.execute(
            "SELECT 1 FROM checkpoints WHERE thread_id = %s LIMIT 1",
            (staged,),
        )
        if await cur.fetchone() is None:
            raise LookupError("Missing staged checkpoint")
    await AsyncPostgresSaver(conn).adelete_thread(canonical)
    await copy_checkpoint_thread(conn, source=staged, target=canonical)
    return True


async def prepare_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    message_ids: list[int],
) -> str:
    """Register and copy a stage atomically under the live claim lock."""
    if not await owns_live_claim(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        generation=generation,
        message_ids=message_ids,
    ):
        raise PermissionError("Turn claim is no longer live")
    staged = staging_thread_id()
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO turn_checkpoint_stages (tenant_id, conversation_id, generation, thread_id)
            VALUES (%s, %s, %s, %s)
            """,
            (tenant_id, conversation_id, generation, staged),
        )
    await copy_checkpoint_thread(
        conn, source=make_thread_id(tenant_id, conversation_id), target=staged
    )
    return staged


async def discard_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    staged: str,
) -> bool:
    """Delete an exact registered stage after its graph writer has stopped.

    Never call while a saver may still write to the stage. The caller owns the
    transaction; deletion of the registry and saver rows rolls back together.
    """
    if not staged.startswith("nova-stage-"):
        raise ValueError("Invalid staging thread")
    await acquire_conversation_turn_lock(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, wait=True
    )
    async with conn.cursor() as cur:
        await cur.execute(
            """
            DELETE FROM turn_checkpoint_stages
            WHERE tenant_id = %s AND conversation_id = %s AND generation = %s
              AND thread_id = %s
            RETURNING thread_id
            """,
            (tenant_id, conversation_id, generation, staged),
        )
        if await cur.fetchone() is None:
            return False
    await AsyncPostgresSaver(conn).adelete_thread(staged)
    return True


async def install_stage_write_fence(conn: Any) -> None:
    """Install guards after saver setup; caller owns the schema transaction.

    Experimental only. Run before any staged writer starts, never per turn.
    """
    async with conn.cursor() as cur:
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            await cur.execute(
                f"CREATE OR REPLACE TRIGGER nova_stage_write_guard "
                f"BEFORE INSERT OR UPDATE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION nova_guard_stage_write()"  # noqa: S608
            )
