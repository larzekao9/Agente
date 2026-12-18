"""Retry policy is independent of the business integration."""

import pytest

from nova.arm.client import ArmApiError, ArmUnavailableError
from nova.channel.inbox_state import classify_error, error_code
from nova.infra.integration_errors import IntegrationError, RetryDisposition


@pytest.mark.parametrize("disposition", ["retry", "permanent"])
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
