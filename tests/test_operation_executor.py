"""Offline executor and reconciliation failure scenarios."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations import executor, reconciliation
from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import OperationRecord


class BookingAdapter:
    """Synthetic non-commerce adapter with authoritative lookup."""

    def __init__(self) -> None:
        self.reservations: dict[str, ConfirmedOutcome] = {}

    async def reserve(self, key: str) -> ConfirmedOutcome:
        outcome = ConfirmedOutcome(OperationStatus.SUCCEEDED, "booking:test-confirmation")
        self.reservations[key] = outcome
        raise TimeoutError("Synthetic lost response")

    async def lookup(self, key: str) -> ConfirmedOutcome | None:
        return self.reservations.get(key)


async def test_lost_booking_response_reconciles_without_redispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = MagicMock()
    conn.commit = AsyncMock()

    @asynccontextmanager
    async def connection(**kwargs: object) -> AsyncIterator[MagicMock]:
        yield conn

    monkeypatch.setattr(executor, "get_db_connection", connection)
    monkeypatch.setattr(reconciliation, "get_db_connection", connection)
    monkeypatch.setattr(reconciliation, "emit_operational_alert", AsyncMock())
    identity = OperationIdentity("tenant", "booking", "action", "reserve")
    prepared = OperationRecord(OperationStatus.PREPARED, 0)
    executing = OperationRecord(OperationStatus.EXECUTING, 1)
    unknown = OperationRecord(OperationStatus.UNKNOWN, 2)
    reconciling = OperationRecord(OperationStatus.RECONCILING, 3)
    succeeded = OperationRecord(OperationStatus.SUCCEEDED, 4)
    monkeypatch.setattr(executor, "prepare", AsyncMock(return_value=prepared))
    execution_transition = AsyncMock(side_effect=[executing, unknown])
    monkeypatch.setattr(executor, "transition", execution_transition)
    adapter = BookingAdapter()

    async def dispatch() -> ConfirmedOutcome:
        conn.commit.assert_awaited_once()
        return await adapter.reserve(identity.key)

    with pytest.raises(OperationOutcomeUnknown):
        await executor.execute_once(
            identity,
            external_key=identity.key,
            request_hash="a" * 64,
            request_ref="test:booking-request",
            dispatch=dispatch,
        )
    assert execution_transition.await_args_list[-1].args[-1] == OperationStatus.UNKNOWN
    monkeypatch.setattr(executor, "prepare", AsyncMock(return_value=unknown))
    dispatch_again = AsyncMock()
    assert (
        await executor.execute_once(
            identity,
            external_key=identity.key,
            request_hash="a" * 64,
            request_ref="test:booking-request",
            dispatch=dispatch_again,
        )
        == unknown
    )
    dispatch_again.assert_not_awaited()
    monkeypatch.setattr(
        reconciliation, "transition", AsyncMock(side_effect=[reconciling, succeeded])
    )

    async def lookup() -> ConfirmedOutcome | None:
        return await adapter.lookup(identity.key)

    assert (
        await reconciliation.reconcile(
            identity,
            unknown,
            capabilities=AdapterCapabilities(status_lookup=True),
            lookup=lookup,
        )
        == succeeded
    )
    assert len(adapter.reservations) == 1


async def test_unsupported_adapter_goes_to_manual_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = MagicMock()
    conn.commit = AsyncMock()

    @asynccontextmanager
    async def connection(**kwargs: object) -> AsyncIterator[MagicMock]:
        yield conn

    monkeypatch.setattr(reconciliation, "get_db_connection", connection)
    monkeypatch.setattr(reconciliation, "emit_operational_alert", AsyncMock())
    manual = OperationRecord(OperationStatus.MANUAL_REVIEW, 3)
    monkeypatch.setattr(reconciliation, "transition", AsyncMock(return_value=manual))
    lookup = AsyncMock()
    result = await reconciliation.reconcile(
        OperationIdentity("tenant", "legacy", "action", "write"),
        OperationRecord(OperationStatus.UNKNOWN, 2),
        capabilities=AdapterCapabilities(),
        lookup=lookup,
    )
    assert result == manual
    lookup.assert_not_awaited()


async def test_confirmed_effect_with_failed_persistence_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = MagicMock()
    conn.commit = AsyncMock(side_effect=[None, OSError("Synthetic database failure")])

    @asynccontextmanager
    async def connection(**kwargs: object) -> AsyncIterator[MagicMock]:
        yield conn

    monkeypatch.setattr(executor, "get_db_connection", connection)
    prepared = OperationRecord(OperationStatus.PREPARED, 0)
    executing = OperationRecord(OperationStatus.EXECUTING, 1)
    succeeded = OperationRecord(OperationStatus.SUCCEEDED, 2)
    monkeypatch.setattr(executor, "prepare", AsyncMock(return_value=prepared))
    monkeypatch.setattr(executor, "transition", AsyncMock(side_effect=[executing, succeeded]))
    dispatch = AsyncMock(return_value=ConfirmedOutcome(OperationStatus.SUCCEEDED, "test:evidence"))
    with pytest.raises(OperationOutcomeUnknown):
        await executor.execute_once(
            OperationIdentity("tenant", "booking", "action", "reserve"),
            external_key="test:key",
            request_hash="a" * 64,
            request_ref="test:request",
            dispatch=dispatch,
        )
    dispatch.assert_awaited_once()


async def test_protected_request_commit_failure_prevents_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = MagicMock()
    conn.commit = AsyncMock(side_effect=OSError("Synthetic commit failure"))

    @asynccontextmanager
    async def connection(**kwargs: object) -> AsyncIterator[MagicMock]:
        yield conn

    monkeypatch.setattr(executor, "get_db_connection", connection)
    store = AsyncMock()
    monkeypatch.setattr(executor, "store_original", store)
    monkeypatch.setattr(
        executor, "prepare", AsyncMock(return_value=OperationRecord(OperationStatus.PREPARED, 0))
    )
    monkeypatch.setattr(
        executor,
        "transition",
        AsyncMock(return_value=OperationRecord(OperationStatus.EXECUTING, 1)),
    )
    dispatch = AsyncMock()
    with pytest.raises(OSError):
        await executor.execute_protected(
            OperationIdentity("tenant", "booking", "action", "reserve"),
            external_key="original-key",
            payload=b"original",
            protector=MagicMock(),
            dispatch=dispatch,
        )
    store.assert_awaited_once()
    dispatch.assert_not_awaited()
