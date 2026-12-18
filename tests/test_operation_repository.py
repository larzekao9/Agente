"""Registry invariants against migrated PostgreSQL; all changes rolled back."""

from uuid import uuid4

import pytest

from nova.infra.db import get_db_connection
from nova.operations.contracts import OperationIdentity, OperationStatus, request_fingerprint
from nova.operations.repository import OperationConflict, expire_claims, prepare, transition


async def test_registry_conflict_and_fencing() -> None:
    identity = OperationIdentity("default", "booking-test", uuid4().hex, "reserve")
    async with get_db_connection(register_pgvector=False) as conn:
        metadata = {
            "external_key": identity.key,
            "request_hash": request_fingerprint(b"synthetic reservation"),
            "request_ref": "test:request",
        }
        initial = await prepare(conn, identity, **metadata)
        assert initial.status == OperationStatus.PREPARED
        assert await prepare(conn, identity, **metadata) == initial
        with pytest.raises(OperationConflict):
            await prepare(conn, identity, **(metadata | {"request_hash": "a" * 64}))
        claimed = await transition(
            conn, identity, initial, OperationStatus.EXECUTING, lease_seconds=60
        )
        assert claimed is not None
        assert (
            await transition(
                conn, identity, initial, OperationStatus.EXECUTING, lease_seconds=60
            )
            is None
        )
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE external_operations SET lease_until = now() - interval '1 second'
                WHERE tenant_id = %s AND integration_id = %s AND operation_id = %s
                """,
                (identity.tenant_id, identity.integration_id, identity.key),
            )
        assert await expire_claims(conn, identity.tenant_id, identity.integration_id) >= 1
        assert (
            await transition(
                conn, identity, claimed, OperationStatus.SUCCEEDED, result_ref="test:evidence"
            )
            is None
        )
        uncertain = await prepare(conn, identity, **metadata)
        assert uncertain.status == OperationStatus.UNKNOWN
        assert uncertain.version > claimed.version
        await conn.rollback()
