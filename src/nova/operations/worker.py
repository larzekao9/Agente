"""Opt-in recovery batches for explicitly registered integration adapters."""

from __future__ import annotations

from typing import Protocol

from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import AdapterCapabilities
from nova.operations.executor import ConfirmedOutcome
from nova.operations.reconciliation import reconcile
from nova.operations.repository import RecoveryCandidate, expire_claims, list_uncertain


class RecoveryAdapter(Protocol):
    @property
    def capabilities(self) -> AdapterCapabilities: ...

    async def lookup(self, candidate: RecoveryCandidate) -> ConfirmedOutcome | None: ...


async def recover_batch(
    tenant_id: str,
    integration_id: str,
    adapter: RecoveryAdapter,
    *,
    limit: int = 50,
) -> int:
    """Recover one scoped batch without holding transactions during adapter calls."""
    async with get_db_connection(register_pgvector=False) as conn:
        await expire_claims(conn, tenant_id, integration_id)
        candidates = await list_uncertain(conn, tenant_id, integration_id, limit=limit)
        await conn.commit()

    async def recover(candidate: RecoveryCandidate) -> bool:
        async def lookup() -> ConfirmedOutcome | None:
            return await adapter.lookup(candidate)

        try:
            result = await reconcile(
                candidate.identity,
                candidate.record,
                capabilities=adapter.capabilities,
                lookup=lookup,
            )
        except OperationOutcomeUnknown:
            return False
        return result is not None

    processed = 0
    for candidate in candidates:
        if await recover(candidate):
            processed += 1
    return processed
