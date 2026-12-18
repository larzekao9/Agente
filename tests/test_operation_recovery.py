"""Recovery policy tests with simulated compare-and-swap ownership."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from nova.operations import reconciliation
from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import OperationRecord


@pytest.mark.parametrize(
    ("lookup_supported", "durable", "claimed", "expected"),
    [
        (True, True, True, "lookup"),
        (False, True, True, "replay"),
        (False, True, False, "none"),
        (False, False, True, "none"),
    ],
)
async def test_recovery_policy(
    monkeypatch: pytest.MonkeyPatch,
    lookup_supported: bool,
    durable: bool,
    claimed: bool,
    expected: str,
) -> None:
    conn = MagicMock()
    conn.commit = AsyncMock()

    @asynccontextmanager
    async def connection(**kwargs: object) -> AsyncIterator[MagicMock]:
        yield conn

    monkeypatch.setattr(reconciliation, "get_db_connection", connection)
    monkeypatch.setattr(reconciliation, "emit_operational_alert", AsyncMock())
    active = OperationRecord(OperationStatus.RECONCILING, 3)
    manual = OperationRecord(OperationStatus.MANUAL_REVIEW, 4)
    terminal = OperationRecord(OperationStatus.SUCCEEDED, 4)
    if not lookup_supported and not durable:
        transitions = [manual]
    elif not claimed:
        transitions = [None]
    else:
        transitions = [active, manual if expected == "lookup" else terminal]
    monkeypatch.setattr(reconciliation, "transition", AsyncMock(side_effect=transitions))
    lookup = AsyncMock(return_value=None)
    replay = AsyncMock(return_value=ConfirmedOutcome(OperationStatus.SUCCEEDED, "evidence"))
    await reconciliation.reconcile(
        OperationIdentity("tenant", "adapter", "action", "write"),
        OperationRecord(OperationStatus.UNKNOWN, 2),
        capabilities=AdapterCapabilities(
            durable_idempotency=durable, status_lookup=lookup_supported
        ),
        lookup=lookup,
        replay=replay,
    )
    assert lookup.await_count == int(expected == "lookup")
    assert replay.await_count == int(expected == "replay")
