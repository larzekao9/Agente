"""Scoped durable request storage with an injected authenticated encryption provider."""

from __future__ import annotations

from typing import Protocol

from nova.operations.contracts import OperationIdentity, request_fingerprint
from nova.operations.repository import Connection, OperationConflict, prepare


class RequestProtector(Protocol):
    def seal(self, payload: bytes, *, context: bytes) -> bytes: ...

    def open(self, sealed: bytes, *, context: bytes) -> bytes: ...


def _context(identity: OperationIdentity) -> bytes:
    return identity.key.encode("ascii")


async def store_original(
    conn: Connection,
    identity: OperationIdentity,
    *,
    external_key: str,
    payload: bytes,
    protector: RequestProtector,
) -> None:
    """Persist metadata and sealed bytes in one caller-owned transaction."""
    await prepare(
        conn,
        identity,
        external_key=external_key,
        request_hash=request_fingerprint(payload),
        request_ref=identity.key,
    )
    sealed = protector.seal(payload, context=_context(identity))
    if not sealed:
        raise ValueError("Empty protected request")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO external_operation_requests
                (tenant_id, integration_id, operation_id, sealed_payload)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (tenant_id, integration_id, operation_id) DO NOTHING
            """,
            (identity.tenant_id, identity.integration_id, identity.key, sealed),
        )
    if await load_original(conn, identity, protector=protector) != payload:
        raise OperationConflict("Protected request mismatch")


async def load_original(
    conn: Connection,
    identity: OperationIdentity,
    *,
    protector: RequestProtector,
) -> bytes:
    """Only trusted callers may supply an authorized tenant and integration identity."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT r.sealed_payload, o.request_hash
            FROM external_operation_requests r
            JOIN external_operations o USING (tenant_id, integration_id, operation_id)
            WHERE r.tenant_id = %s AND r.integration_id = %s AND r.operation_id = %s
            """,
            (identity.tenant_id, identity.integration_id, identity.key),
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError("Protected request unavailable")
    sealed = row["sealed_payload"]
    if not isinstance(sealed, bytes):
        raise TypeError("Invalid protected request")
    payload = protector.open(sealed, context=_context(identity))
    if request_fingerprint(payload) != row["request_hash"]:
        raise OperationConflict("Protected request integrity mismatch")
    return payload
