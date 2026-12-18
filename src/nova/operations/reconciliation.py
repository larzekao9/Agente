"""Recover uncertain operations without re-running conversational decisions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import OperationRecord, transition


async def reconcile(
    identity: OperationIdentity,
    expected: OperationRecord,
    *,
    capabilities: AdapterCapabilities,
    lookup: Callable[[], Awaitable[ConfirmedOutcome | None]],
    lease_seconds: int = 60,
    replay: Callable[[], Awaitable[ConfirmedOutcome | None]] | None = None,
) -> OperationRecord | None:
    """Prefer authoritative lookup; replay requires explicit opt-in and durable idempotency.

    The trusted adapter must bind lookup and evidence to the original action.
    An inconclusive lookup is not evidence of rejection.
    """
    if expected.status != OperationStatus.UNKNOWN:
        raise ValueError("Only uncertain operations can be reconciled")
    allow_replay = capabilities.durable_idempotency and replay is not None
    async with get_db_connection(register_pgvector=False) as conn:
        if not capabilities.status_lookup and not allow_replay:
            manual = await transition(conn, identity, expected, OperationStatus.MANUAL_REVIEW)
            await conn.commit()
            return manual
        claimed = await transition(
            conn, identity, expected, OperationStatus.RECONCILING, lease_seconds=lease_seconds
        )
        await conn.commit()
    if claimed is None:
        return None
    try:
        if capabilities.status_lookup:
            outcome = await lookup()
        elif replay is not None and allow_replay:
            outcome = await replay()
        else:
            outcome = None
    except Exception as exc:
        async with get_db_connection(register_pgvector=False) as conn:
            await transition(conn, identity, claimed, OperationStatus.UNKNOWN)
            await conn.commit()
        raise OperationOutcomeUnknown("Reconciliation lookup failed") from exc
    async with get_db_connection(register_pgvector=False) as conn:
        if outcome is None:
            result = await transition(conn, identity, claimed, OperationStatus.MANUAL_REVIEW)
        else:
            result = await transition(
                conn, identity, claimed, outcome.status, result_ref=outcome.evidence_ref
            )
        await conn.commit()
    return result
