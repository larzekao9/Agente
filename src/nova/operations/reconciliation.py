"""Recover uncertain operations without re-running conversational decisions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import Connection, OperationRecord, transition
from nova.operations.request_store import RequestProtector, store_result
from nova.ops.observability import emit_operational_alert


async def _manual_review(
    conn: Connection, identity: OperationIdentity, expected: OperationRecord
) -> OperationRecord | None:
    result = await transition(conn, identity, expected, OperationStatus.MANUAL_REVIEW)
    if result is not None:
        await emit_operational_alert(
            conn,
            tenant_id=identity.tenant_id,
            severity="critical",
            alert_type="external_operation_manual_review",
            message="External operation requires authorized manual reconciliation",
            details={"operation_id": identity.key, "integration_id": identity.integration_id},
        )
    return result


async def reconcile(
    identity: OperationIdentity,
    expected: OperationRecord,
    *,
    capabilities: AdapterCapabilities,
    lookup: Callable[[], Awaitable[ConfirmedOutcome | None]],
    lease_seconds: int = 60,
    replay: Callable[[], Awaitable[ConfirmedOutcome | None]] | None = None,
    settings: Settings | None = None,
    result_protector: RequestProtector | None = None,
    timeout_seconds: float = 30,
) -> OperationRecord | None:
    """Prefer authoritative lookup; replay requires explicit opt-in and durable idempotency.

    The trusted adapter must bind lookup and evidence to the original action.
    An inconclusive lookup is not evidence of rejection.
    """
    if not 0 < timeout_seconds < lease_seconds:
        raise ValueError("Recovery timeout must be shorter than lease")
    if expected.status != OperationStatus.UNKNOWN:
        raise ValueError("Only uncertain operations can be reconciled")
    allow_replay = capabilities.durable_idempotency and replay is not None
    async with get_db_connection(settings=settings, register_pgvector=False) as conn:
        if not capabilities.status_lookup and not allow_replay:
            manual = await _manual_review(conn, identity, expected)
            await conn.commit()
            return manual
        claimed = await transition(
            conn, identity, expected, OperationStatus.RECONCILING, lease_seconds=lease_seconds
        )
        await conn.commit()
    if claimed is None:
        return None
    try:
        async with asyncio.timeout(timeout_seconds):
            if capabilities.status_lookup:
                outcome = await lookup()
            elif replay is not None and allow_replay:
                outcome = await replay()
            else:
                outcome = None
    except Exception as exc:
        async with get_db_connection(settings=settings, register_pgvector=False) as conn:
            await transition(conn, identity, claimed, OperationStatus.UNKNOWN)
            await conn.commit()
        raise OperationOutcomeUnknown("Reconciliation lookup failed") from exc
    async with get_db_connection(settings=settings, register_pgvector=False) as conn:
        if outcome is None:
            result = await _manual_review(conn, identity, claimed)
        else:
            result = await transition(
                conn, identity, claimed, outcome.status, result_ref=outcome.evidence_ref
            )
            if result is not None and outcome.result_payload is not None:
                if result_protector is None:
                    raise ValueError("Protected reconciliation result requires encryption")
                await store_result(conn, identity, outcome.result_payload, result_protector)
        await conn.commit()
    return result
