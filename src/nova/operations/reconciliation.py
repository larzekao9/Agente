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
) -> OperationRecord | None:
    """Only authoritative lookup is enabled; replay requires a future proof contract.

    The trusted adapter must bind lookup and evidence to the original action.
    An inconclusive lookup is not evidence of rejection.
    """
    if expected.status != OperationStatus.UNKNOWN:
        raise ValueError("Only uncertain operations can be reconciled")
    async with get_db_connection(register_pgvector=False) as conn:
        if not capabilities.status_lookup:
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
        outcome = await lookup()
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
