"""Staged checkpoint lifecycle using the pinned PostgreSQL saver schema.

Global lock ordering (when an operation needs each scope):
  1. customer privacy advisory fence
  2. conversation advisory locks, ascending conversation_id for bulk operations
  3. conversations row lock (FOR UPDATE)
  4. inbox_messages row locks (FOR UPDATE)
  5. turn_checkpoint_stages row lock (FOR UPDATE / FOR KEY SHARE via write-fence trigger)
  6. checkpoints / checkpoint_blobs / checkpoint_writes rows

Direct graph writers on a staged thread take FOR KEY SHARE on turn_checkpoint_stages
inside the BEFORE INSERT OR UPDATE trigger before touching checkpoint tables. The trigger
also rejects stages captured at an older customer privacy version.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import uuid4

import structlog
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.memory.privacy import acquire_customer_privacy_fence
from nova.orchestration.turn_fence import owns_live_claim
from nova.orchestration.turn_lock import acquire_conversation_turn_lock

logger = structlog.get_logger(__name__)

STAGE_PREFIX = "nova-stage-"
_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
_TRIGGER_NAME = "nova_stage_write_guard"
_SCHEMA_FENCE_LOCK_KEY = (
    int.from_bytes(hashlib.sha256(b"nova:stage_write_fence:v1").digest()[:8], "big")
    & 0x7FFF_FFFF_FFFF_FFFF
)


def _canonical_thread_id(tenant_id: str, conversation_id: int | str) -> str:
    return f"{tenant_id}:{conversation_id}"


def staging_thread_id() -> str:
    """Disjoint from canonical tenant:conversation thread identifiers."""
    return STAGE_PREFIX + uuid4().hex


def is_staging_thread_id(thread_id: str) -> bool:
    return thread_id.startswith(STAGE_PREFIX)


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


async def _delete_thread_rows(conn: Any, thread_id: str) -> None:
    """Delete all saver rows for a single thread inside the caller's transaction."""
    await AsyncPostgresSaver(conn).adelete_thread(thread_id)


async def prepare_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    message_ids: list[int],
    copy_canonical: bool = True,
) -> str:
    """Register and optionally seed a stage atomically under the live claim lock."""
    if not await owns_live_claim(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        generation=generation,
        message_ids=message_ids,
    ):
        raise PermissionError("Turn claim is no longer live")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT cu.privacy_version
            FROM conversations c
            JOIN customers cu
              ON cu.tenant_id = c.tenant_id AND cu.id = c.customer_id
            WHERE c.tenant_id = %s AND c.id = %s
            """,
            (tenant_id, conversation_id),
        )
        privacy_row = await cur.fetchone()
    if privacy_row is None:
        raise LookupError("Customer not found")
    staged = staging_thread_id()
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO turn_checkpoint_stages
                (tenant_id, conversation_id, generation, thread_id, privacy_version)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                tenant_id,
                conversation_id,
                generation,
                staged,
                int(privacy_row["privacy_version"]),
            ),
        )
    if copy_canonical:
        await copy_checkpoint_thread(
            conn,
            source=_canonical_thread_id(tenant_id, conversation_id),
            target=staged,
        )
    return staged


async def publish_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    message_ids: list[int],
    staged: str,
    consume: bool = False,
) -> bool:
    """Publish a registered stage into canonical; caller commits with inbox/outbox.

    When `consume=True`, removes the stage registry row and staged checkpoint rows
    atomically in the same transaction so no orphan stage data survives publication.
    """
    canonical = _canonical_thread_id(tenant_id, conversation_id)
    if not is_staging_thread_id(staged) or staged == canonical:
        raise ValueError("Invalid staging thread")
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT customer_id FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
        )
        conversation = await cur.fetchone()
    if conversation is None:
        return False
    await acquire_customer_privacy_fence(
        conn,
        tenant_id=tenant_id,
        customer_id=int(conversation["customer_id"]),
    )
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
            SELECT 1
            FROM turn_checkpoint_stages s
            JOIN conversations c
              ON c.tenant_id = s.tenant_id AND c.id = s.conversation_id
            JOIN customers cu
              ON cu.tenant_id = c.tenant_id AND cu.id = c.customer_id
            WHERE s.tenant_id = %s AND s.conversation_id = %s AND s.generation = %s
              AND s.thread_id = %s AND s.privacy_version = cu.privacy_version
            FOR UPDATE OF s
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
    await _delete_thread_rows(conn, canonical)
    await copy_checkpoint_thread(conn, source=staged, target=canonical)
    if consume:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM turn_checkpoint_stages
                WHERE tenant_id = %s AND conversation_id = %s AND generation = %s
                  AND thread_id = %s
                """,
                (tenant_id, conversation_id, generation, staged),
            )
        await _delete_thread_rows(conn, staged)
    return True


async def discard_checkpoint_stage(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    staged: str,
    _lock_held: bool = False,
) -> bool:
    """Delete an exact registered stage after its graph writer has stopped.

    Never call while a saver may still write to the stage. The caller owns the
    transaction; deletion of the registry and saver rows rolls back together.
    """
    if not is_staging_thread_id(staged):
        raise ValueError("Invalid staging thread")
    if not _lock_held:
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
    await _delete_thread_rows(conn, staged)
    return True


async def discard_stage_if_abandoned(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    generation: int,
    staged: str,
) -> bool:
    """Atomically discard a stage only if its generation is superseded or lease expired.

    Uses a non-blocking turn lock so concurrent workers and sweepers never stall or
    deadlock each other. Never deletes an active stage based on age alone.
    """
    if not is_staging_thread_id(staged):
        raise ValueError("Invalid staging thread")
    if not await acquire_conversation_turn_lock(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, wait=False
    ):
        return False
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT turn_generation FROM conversations
            WHERE tenant_id = %s AND id = %s
            FOR UPDATE
            """,
            (tenant_id, conversation_id),
        )
        conv = await cur.fetchone()
        if conv is None:
            return False
        current_gen = int(conv["turn_generation"])
        if generation > current_gen:
            return False
        if generation == current_gen:
            await cur.execute(
                """
                SELECT 1 FROM inbox_messages
                WHERE tenant_id = %s AND conversation_id = %s
                  AND status = 'processing' AND lease_expires_at > clock_timestamp()
                LIMIT 1
                FOR UPDATE
                """,
                (tenant_id, conversation_id),
            )
            if await cur.fetchone() is not None:
                # Active live claim still owns this generation: never delete.
                return False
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
    await _delete_thread_rows(conn, staged)
    return True


async def cleanup_abandoned_stages(
    settings: Settings,
    *,
    tenant_id: str | None = None,
    limit: int = 50,
) -> int:
    """Idempotent, bounded, multi-tenant sweeper for abandoned checkpoint stages.

    Candidates are stages whose generation is strictly behind the conversation's
    `turn_generation`, or whose generation matches with no live `processing` lease.
    Each candidate is re-verified under lock in its own short transaction.
    """
    if limit <= 0:
        return 0
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        if tenant_id is not None:
            await cur.execute(
                """
                SELECT s.tenant_id, s.conversation_id, s.generation, s.thread_id
                FROM turn_checkpoint_stages s
                JOIN conversations c
                  ON c.id = s.conversation_id AND c.tenant_id = s.tenant_id
                WHERE s.tenant_id = %s
                  AND (
                    s.generation < c.turn_generation
                    OR (
                      s.generation = c.turn_generation
                      AND NOT EXISTS (
                        SELECT 1 FROM inbox_messages i
                        WHERE i.tenant_id = s.tenant_id
                          AND i.conversation_id = s.conversation_id
                          AND i.status = 'processing'
                          AND i.lease_expires_at > clock_timestamp()
                      )
                    )
                  )
                ORDER BY s.created_at ASC, s.conversation_id ASC, s.generation ASC
                LIMIT %s
                """,
                (tenant_id, limit),
            )
        else:
            await cur.execute(
                """
                SELECT s.tenant_id, s.conversation_id, s.generation, s.thread_id
                FROM turn_checkpoint_stages s
                JOIN conversations c
                  ON c.id = s.conversation_id AND c.tenant_id = s.tenant_id
                WHERE (
                    s.generation < c.turn_generation
                    OR (
                      s.generation = c.turn_generation
                      AND NOT EXISTS (
                        SELECT 1 FROM inbox_messages i
                        WHERE i.tenant_id = s.tenant_id
                          AND i.conversation_id = s.conversation_id
                          AND i.status = 'processing'
                          AND i.lease_expires_at > clock_timestamp()
                      )
                    )
                  )
                ORDER BY s.created_at ASC, s.conversation_id ASC, s.generation ASC
                LIMIT %s
                """,
                (limit,),
            )
        candidates = list(await cur.fetchall())

    cleaned = 0
    for row in candidates:
        row_tenant = str(row["tenant_id"])
        row_conv = int(str(row["conversation_id"]))
        row_gen = int(str(row["generation"]))
        row_thread = str(row["thread_id"])
        async with get_db_connection(settings, register_pgvector=False) as conn:
            removed = await discard_stage_if_abandoned(
                conn,
                tenant_id=row_tenant,
                conversation_id=row_conv,
                generation=row_gen,
                staged=row_thread,
            )
            await conn.commit()
        if removed:
            cleaned += 1
    if cleaned:
        logger.info("abandoned_checkpoint_stages_cleaned", count=cleaned)
    return cleaned


async def erase_customer_checkpoints(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    locked_conversation_id: int | None = None,
) -> dict[str, int]:
    """Delete canonical and staged checkpoints for every conversation of a customer.

    The customer privacy fence is acquired before conversation locks. Conversations
    are then locked in ascending ID order.
    """
    await acquire_customer_privacy_fence(conn, tenant_id=tenant_id, customer_id=customer_id)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT to_regclass('checkpoints') IS NOT NULL AS has_cp,
                   to_regclass('turn_checkpoint_stages') IS NOT NULL AS has_stages
            """
        )
        tables = await cur.fetchone()
        if not tables or not tables["has_cp"]:
            return {"canonical_deleted": 0, "stages_deleted": 0}
        await cur.execute(
            """
            SELECT id FROM conversations
            WHERE tenant_id = %s AND customer_id = %s
            ORDER BY id ASC
            """,
            (tenant_id, customer_id),
        )
        conv_ids = [int(str(r["id"])) for r in await cur.fetchall()]

    for conv_id in conv_ids:
        if conv_id != locked_conversation_id:
            await acquire_conversation_turn_lock(
                conn, tenant_id=tenant_id, conversation_id=conv_id, wait=True
            )

    stages_deleted = 0
    for conv_id in conv_ids:
        if tables["has_stages"]:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    DELETE FROM turn_checkpoint_stages
                    WHERE tenant_id = %s AND conversation_id = %s
                    RETURNING thread_id
                    """,
                    (tenant_id, conv_id),
                )
                stage_threads = [str(r["thread_id"]) for r in await cur.fetchall()]
            for staged in stage_threads:
                await _delete_thread_rows(conn, staged)
                stages_deleted += 1
        await _delete_thread_rows(conn, _canonical_thread_id(tenant_id, conv_id))

    return {"canonical_deleted": len(conv_ids), "stages_deleted": stages_deleted}


async def stage_write_fence_ready(conn: Any) -> bool:
    """Return True when the fence function and all three table triggers exist."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT count(*)::int AS n
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal
              AND t.tgname = %s
              AND p.proname = 'nova_guard_stage_write'
              AND c.relname = ANY(%s)
            """,
            (_TRIGGER_NAME, list(_CHECKPOINT_TABLES)),
        )
        row = await cur.fetchone()
    return bool(row and int(str(row["n"])) == len(_CHECKPOINT_TABLES))


async def install_stage_write_fence(conn: Any) -> None:
    """Install guards idempotently after saver setup; caller owns the schema transaction.

    Serialized via an advisory lock and skips DDL when all triggers are already
    present, so concurrent startup does not race or take unnecessary table locks.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_FENCE_LOCK_KEY,))
        await cur.execute("SELECT to_regprocedure('nova_guard_stage_write()') IS NOT NULL AS ok")
        row = await cur.fetchone()
        if not row or not row["ok"]:
            raise RuntimeError("Migration 023_stage_write_fence must be applied before setup")
        await cur.execute(
            """
            SELECT c.relname AS tbl
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE NOT t.tgisinternal
              AND t.tgname = %s
              AND p.proname = 'nova_guard_stage_write'
              AND c.relname = ANY(%s)
            """,
            (_TRIGGER_NAME, list(_CHECKPOINT_TABLES)),
        )
        installed = {str(r["tbl"]) for r in await cur.fetchall()}
        for table in _CHECKPOINT_TABLES:
            if table in installed:
                continue
            await cur.execute(
                f"CREATE OR REPLACE TRIGGER {_TRIGGER_NAME} "
                f"BEFORE INSERT OR UPDATE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION nova_guard_stage_write()"  # noqa: S608
            )
