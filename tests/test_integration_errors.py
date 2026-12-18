"""Retry policy is independent of the business integration."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from nova.arm.client import ArmApiError, ArmUnavailableError
from nova.channel.inbox_state import classify_error, error_code, record_failure
from nova.infra.integration_errors import (
    IntegrationError,
    OperationOutcomeUnknown,
    RetryDisposition,
)


@pytest.mark.parametrize("disposition", ["retry", "permanent", "unknown"])
def test_non_arm_adapter(disposition: RetryDisposition) -> None:
    class BookingError(IntegrationError):
        pass

    error = BookingError("private customer data", disposition=disposition)
    assert classify_error(error) == disposition
    assert error_code(error) == "BookingError"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "permanent"),
        (401, "permanent"),
        (403, "permanent"),
        (409, "retry"),
        (422, "permanent"),
        (429, "retry"),
        (500, "retry"),
    ],
)
def test_arm_status_compatibility(status: int, expected: str) -> None:
    error = ArmApiError(status_code=status, codigo="private-data", message="private message")
    assert classify_error(error) == expected
    assert error_code(error) == "ArmApiError"
    assert error.codigo == "private-data"
    assert isinstance(error, RuntimeError)


def test_unavailable_and_generic_errors() -> None:
    assert classify_error(ArmUnavailableError("offline")) == "retry"
    assert classify_error(TimeoutError()) == "retry"


@pytest.mark.asyncio
async def test_unknown_outcome_does_not_retry_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    error = OperationOutcomeUnknown("private customer data")
    assert classify_error(error) == "unknown"
    assert error_code(error) == "OperationOutcomeUnknown"

    conn = MagicMock()
    cursor = AsyncMock()
    conn.cursor.return_value.__aenter__.return_value = cursor
    cursor.fetchall.return_value = [{"id": 1, "attempts": 1}]
    mark_failed = AsyncMock(return_value=False)
    monkeypatch.setattr("nova.channel.inbox_state.mark_failed", mark_failed)

    result = await record_failure(
        conn,
        tenant_id="tenant-test",
        conversation_id=1,
        error=error,
        max_attempts=5,
        human_available=False,
    )

    assert result == "failed"
    mark_failed.assert_awaited_once_with(
        conn,
        tenant_id="tenant-test",
        conversation_id=1,
        code="OperationOutcomeUnknown",
        human_available=False,
    )
    assert cursor.execute.await_count == 1
