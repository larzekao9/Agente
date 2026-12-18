"""Opt-in recovery batches for explicitly registered integration adapters."""

from __future__ import annotations

from typing import Protocol

from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import AdapterCapabilities, request_fingerprint
from nova.operations.executor import ConfirmedOutcome
from nova.operations.reconciliation import reconcile
from nova.operations.repository import RecoveryCandidate, expire_claims, list_uncertain
from nova.operations.request_store import RequestProtector, load_original


class RecoveryAdapter(Protocol):
    @property
    def capabilities(self) -> AdapterCapabilities: ...

    async def lookup(self, candidate: RecoveryCandidate) -> ConfirmedOutcome | None: ...


class GuaranteedReplay(Protocol):
    async def replay_if_guaranteed(
        self, candidate: RecoveryCandidate, payload: bytes
    ) -> ConfirmedOutcome | None: ...


async def recover_batch(
    tenant_id: str,
    integration_id: str,
    adapter: RecoveryAdapter,
    *,
    limit: int = 50,
    protector: RequestProtector | None = None,
    replay_adapter: GuaranteedReplay | None = None,
) -> int:
    """Recover one scoped batch without holding transactions during adapter calls."""
    if (protector is None) != (replay_adapter is None):
        raise ValueError("Replay requires both a protector and a trusted adapter")
    async with get_db_connection(register_pgvector=False) as conn:
        await expire_claims(conn, tenant_id, integration_id)
        candidates = await list_uncertain(conn, tenant_id, integration_id, limit=limit)
        await conn.commit()

    async def recover(candidate: RecoveryCandidate) -> bool:
        async def lookup() -> ConfirmedOutcome | None:
            return await adapter.lookup(candidate)

        async def replay() -> ConfirmedOutcome | None:
            if protector is None or replay_adapter is None:
                return None
            async with get_db_connection(register_pgvector=False) as conn:
                payload = await load_original(conn, candidate.identity, protector=protector)
            if request_fingerprint(payload) != candidate.request_hash:
                return None
            return await replay_adapter.replay_if_guaranteed(candidate, payload)

        try:
            result = await reconcile(
                candidate.identity,
                candidate.record,
                capabilities=adapter.capabilities,
                lookup=lookup,
                replay=replay if replay_adapter is not None else None,
            )
        except OperationOutcomeUnknown:
            return False
        return result is not None

    processed = 0
    for candidate in candidates:
        if await recover(candidate):
            processed += 1
    return processed
