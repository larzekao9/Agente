"""Opt-in executor for trusted, already authorized external actions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import OperationIdentity, OperationStatus, request_fingerprint
from nova.operations.repository import OperationRecord, prepare, transition
from nova.operations.request_store import RequestProtector, store_original


@dataclass(frozen=True, slots=True)
class ConfirmedOutcome:
    status: OperationStatus
    evidence_ref: str

    def __post_init__(self) -> None:
        if self.status not in (OperationStatus.SUCCEEDED, OperationStatus.REJECTED):
            raise ValueError("Outcome must be terminal")
        if not self.evidence_ref:
            raise ValueError("Outcome evidence is required")


async def execute_once(
    identity: OperationIdentity,
    *,
    external_key: str,
    request_hash: str,
    request_ref: str,
    dispatch: Callable[[], Awaitable[ConfirmedOutcome]],
    lease_seconds: int = 60,
    protected_payload: bytes | None = None,
    protector: RequestProtector | None = None,
) -> OperationRecord:
    """Dispatch only after a committed claim; never redispatch an existing claim.

    The trusted caller must bind dispatch to the exact authorized request.
    Cancellation or process death leaves a lease for later reconciliation.
    """
    if (protected_payload is None) != (protector is None):
        raise ValueError("Protected execution requires payload and protector")
    if protected_payload is not None and (
        request_hash != request_fingerprint(protected_payload) or request_ref != identity.key
    ):
        raise ValueError("Protected request metadata mismatch")
    async with get_db_connection(register_pgvector=False) as conn:
        if protected_payload is not None and protector is not None:
            await store_original(
                conn,
                identity,
                external_key=external_key,
                payload=protected_payload,
                protector=protector,
            )
        record = await prepare(
            conn,
            identity,
            external_key=external_key,
            request_hash=request_hash,
            request_ref=request_ref,
        )
        if record.status != OperationStatus.PREPARED:
            await conn.commit()
            return record
        claimed = await transition(
            conn, identity, record, OperationStatus.EXECUTING, lease_seconds=lease_seconds
        )
        await conn.commit()
    if claimed is None:
        raise OperationOutcomeUnknown("Operation claim lost")
    try:
        outcome = await dispatch()
    except Exception as exc:
        try:
            async with get_db_connection(register_pgvector=False) as conn:
                await transition(conn, identity, claimed, OperationStatus.UNKNOWN)
                await conn.commit()
        except Exception as persistence_error:
            raise OperationOutcomeUnknown("Uncertain operation could not be recorded") from (
                persistence_error
            )
        raise OperationOutcomeUnknown() from exc
    try:
        async with get_db_connection(register_pgvector=False) as conn:
            finished = await transition(
                conn, identity, claimed, outcome.status, result_ref=outcome.evidence_ref
            )
            await conn.commit()
    except Exception as exc:
        raise OperationOutcomeUnknown("External outcome could not be recorded") from exc
    if finished is None:
        raise OperationOutcomeUnknown("Operation outcome requires reconciliation")
    return finished


async def execute_protected(
    identity: OperationIdentity,
    *,
    external_key: str,
    payload: bytes,
    protector: RequestProtector,
    dispatch: Callable[[str, bytes], Awaitable[ConfirmedOutcome]],
    lease_seconds: int = 60,
) -> OperationRecord:
    """Bind the original authorized bytes and key to the dispatch boundary."""

    async def send() -> ConfirmedOutcome:
        return await dispatch(external_key, payload)

    return await execute_once(
        identity,
        external_key=external_key,
        request_hash=request_fingerprint(payload),
        request_ref=identity.key,
        dispatch=send,
        lease_seconds=lease_seconds,
        protected_payload=payload,
        protector=protector,
    )
