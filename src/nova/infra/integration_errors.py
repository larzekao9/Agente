"""Integration failures understood by infrastructure without domain dependencies."""

from __future__ import annotations

from typing import Literal

RetryDisposition = Literal["retry", "permanent"]


class IntegrationError(RuntimeError):
    """An adapter failure with an explicit retry disposition.

    Adapters must only declare retry when replay is safe under their contract.
    Exception messages are not suitable for operational logs.
    """

    def __init__(self, message: str, *, disposition: RetryDisposition) -> None:
        super().__init__(message)
        self.disposition = disposition
