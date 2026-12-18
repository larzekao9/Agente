"""Integration failures understood by infrastructure without domain dependencies."""

from __future__ import annotations

from typing import Literal

RetryDisposition = Literal["retry", "permanent", "unknown"]


class IntegrationError(RuntimeError):
    """An adapter failure with an explicit retry disposition.

    Adapters must only declare retry when replay is safe under their contract.
    Unknown means an external effect may have occurred; do not replay the turn.
    Exception messages are not suitable for operational logs.
    """

    def __init__(self, message: str, *, disposition: RetryDisposition) -> None:
        super().__init__(message)
        self.disposition = disposition


class OperationOutcomeUnknown(IntegrationError):
    """An external operation may have committed without a confirmed result.

    This is not a retry instruction. Recovery requires independent evidence
    or an adapter contract that guarantees safe replay of the same operation.
    """

    def __init__(self, message: str = "External operation outcome unknown") -> None:
        super().__init__(message, disposition="unknown")
