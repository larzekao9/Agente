"""Experimental checkpoint staging using the pinned PostgreSQL saver schema.

Not wired into runtime. Caller must fence publication and own its transaction.
"""

from typing import Any
from uuid import uuid4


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
