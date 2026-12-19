"""Conservative replay boundary for trusted integration adapters."""

from __future__ import annotations

from typing import Protocol

from nova.operations.contracts import AdapterCapabilities, request_fingerprint
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import RecoveryCandidate


class ReplayAdapter(Protocol):
    @property
    def capabilities(self) -> AdapterCapabilities: ...

    async def load_original(self, candidate: RecoveryCandidate) -> bytes: ...

    async def replay_if_guaranteed(
        self, candidate: RecoveryCandidate, payload: bytes
    ) -> ConfirmedOutcome | None:
        """Atomically enforce the external guarantee and reuse candidate.external_key.

        Return None without dispatch when the guarantee cannot be established.
        """
        ...


async def replay_original(
    candidate: RecoveryCandidate, adapter: ReplayAdapter
) -> ConfirmedOutcome | None:
    """Called only by a claimed recovery owner; never reconstruct a request."""
    if not adapter.capabilities.durable_idempotency:
        return None
    payload = await adapter.load_original(candidate)
    if request_fingerprint(payload) != candidate.request_hash:
        return None
    return await adapter.replay_if_guaranteed(candidate, payload)
