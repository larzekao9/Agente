"""Monotonic privacy fencing shared by memory writers and forget requests."""

from __future__ import annotations

import hashlib
from typing import Any


def customer_privacy_lock_key(tenant_id: str, customer_id: int) -> int:
    digest = hashlib.sha256(f"nova:privacy:{tenant_id}:{customer_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False) & 0x7FFF_FFFF_FFFF_FFFF


async def customer_privacy_version(conn: Any, *, tenant_id: str, customer_id: int) -> int:
    """Read the current privacy version without retaining a row lock."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT privacy_version FROM customers WHERE tenant_id = %s AND id = %s",
            (tenant_id, customer_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError("Customer not found")
    return int(row["privacy_version"])


async def acquire_customer_privacy_fence(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    privacy_fence_held: bool = False,
) -> int:
    """Lock a tenant/customer fence before conversation or stage locks."""
    async with conn.cursor() as cur:
        if not privacy_fence_held:
            await cur.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (customer_privacy_lock_key(tenant_id, customer_id),),
            )
        await cur.execute(
            """
            SELECT privacy_version FROM customers
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, customer_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError("Customer not found")
    return int(row["privacy_version"])
