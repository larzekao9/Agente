"""Stable operation identity and conservative recovery contracts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class OperationIdentity:
    """Scope an authorized action independently of its transport and payload."""

    tenant_id: str
    integration_id: str
    action_id: str
    operation_type: str

    def __post_init__(self) -> None:
        for value in (self.tenant_id, self.integration_id, self.action_id, self.operation_type):
            if not value or value != value.strip():
                raise ValueError("Operation identity fields must be nonempty and canonical")

    @property
    def key(self) -> str:
        parts = [self.tenant_id, self.integration_id, self.action_id, self.operation_type]
        encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return "nova:v1:" + hashlib.sha256(encoded).hexdigest()


def request_fingerprint(canonical_payload: bytes) -> str:
    """Hash adapter-canonicalized bytes; never use this as the action identity."""
    return hashlib.sha256(canonical_payload).hexdigest()


class OperationStatus(StrEnum):
    PREPARED = "prepared"
    EXECUTING = "executing"
    UNKNOWN = "unknown"
    RECONCILING = "reconciling"
    SUCCEEDED = "succeeded"
    REJECTED = "rejected"
    MANUAL_REVIEW = "manual_review"


_TRANSITIONS: dict[OperationStatus, frozenset[OperationStatus]] = {
    OperationStatus.PREPARED: frozenset({OperationStatus.EXECUTING}),
    OperationStatus.EXECUTING: frozenset(
        {OperationStatus.SUCCEEDED, OperationStatus.REJECTED, OperationStatus.UNKNOWN}
    ),
    OperationStatus.UNKNOWN: frozenset(
        {OperationStatus.RECONCILING, OperationStatus.MANUAL_REVIEW}
    ),
    OperationStatus.RECONCILING: frozenset(
        {
            OperationStatus.SUCCEEDED,
            OperationStatus.REJECTED,
            OperationStatus.UNKNOWN,
            OperationStatus.MANUAL_REVIEW,
        }
    ),
    OperationStatus.MANUAL_REVIEW: frozenset(
        {OperationStatus.SUCCEEDED, OperationStatus.REJECTED}
    ),
    OperationStatus.SUCCEEDED: frozenset(),
    OperationStatus.REJECTED: frozenset(),
}


def can_transition(current: OperationStatus, target: OperationStatus) -> bool:
    """Check structural transitions only; callers must verify outcome evidence."""
    return target in _TRANSITIONS[current]


@dataclass(frozen=True, slots=True)
class AdapterCapabilities:
    """Capabilities default to unsafe until explicitly guaranteed by an adapter."""

    durable_idempotency: bool = False
    status_lookup: bool = False


class RecoveryStrategy(StrEnum):
    LOOKUP = "lookup"
    SAME_REQUEST_REPLAY = "same_request_replay"
    MANUAL_REVIEW = "manual_review"


def recovery_strategy(capabilities: AdapterCapabilities) -> RecoveryStrategy:
    """Prefer lookup; replay requires the original key and exact authorized request."""
    if capabilities.status_lookup:
        return RecoveryStrategy.LOOKUP
    if capabilities.durable_idempotency:
        return RecoveryStrategy.SAME_REQUEST_REPLAY
    return RecoveryStrategy.MANUAL_REVIEW
