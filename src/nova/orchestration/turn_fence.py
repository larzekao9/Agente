"""Generation fencing primitives; callers own the short transaction."""

from __future__ import annotations

from typing import Any

from nova.orchestration.turn_lock import acquire_conversation_turn_lock


async def advance_generation(conn: Any, *, tenant_id: str, conversation_id: int) -> int:
    """Call only after a successful inbox claim in the same transaction."""
    await acquire_conversation_turn_lock(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, wait=True
    )
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations SET turn_generation = turn_generation + 1
            WHERE tenant_id = %s AND id = %s
            RETURNING turn_generation
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError("Conversation not found")
    return int(row["turn_generation"])


async def owns_generation(
    conn: Any, *, tenant_id: str, conversation_id: int, generation: int
) -> bool:
    """Hold the conversation lock until the caller commits or rolls back."""
    if generation <= 0:
        return False
    await acquire_conversation_turn_lock(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, wait=True
    )
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT turn_generation FROM conversations
            WHERE tenant_id = %s AND id = %s
            FOR UPDATE
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    return row is not None and int(row["turn_generation"]) == generation
