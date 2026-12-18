"""Offline invariants for domain-independent operation contracts."""

from dataclasses import replace

import pytest

from nova.operations.contracts import (
    AdapterCapabilities,
    OperationIdentity,
    OperationStatus,
    RecoveryStrategy,
    can_transition,
    recovery_strategy,
    request_fingerprint,
)


def test_identity_is_stable_and_scoped() -> None:
    identity = OperationIdentity("tenant-a", "booking", "action-1", "reserve")
    assert identity.key == OperationIdentity("tenant-a", "booking", "action-1", "reserve").key
    assert len(identity.key) <= 128
    assert identity.key != replace(identity, tenant_id="tenant-b").key
    assert identity.key != replace(identity, integration_id="erp").key
    assert identity.key != replace(identity, action_id="action-2").key
    assert identity.key != replace(identity, operation_type="cancel").key


def test_identity_has_no_delimiter_collision() -> None:
    assert (
        OperationIdentity("a:b", "c", "d", "e").key
        != OperationIdentity("a", "b:c", "d", "e").key
    )


@pytest.mark.parametrize("value", ["", " ", " action", "action "])
def test_identity_rejects_noncanonical_fields(value: str) -> None:
    with pytest.raises(ValueError):
        OperationIdentity("tenant", "booking", value, "reserve")


def test_payload_fingerprint_detects_changes() -> None:
    assert request_fingerprint(b"original") == request_fingerprint(b"original")
    assert request_fingerprint(b"original") != request_fingerprint(b"changed")


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        (AdapterCapabilities(), RecoveryStrategy.MANUAL_REVIEW),
        (AdapterCapabilities(durable_idempotency=True), RecoveryStrategy.SAME_REQUEST_REPLAY),
        (AdapterCapabilities(status_lookup=True), RecoveryStrategy.LOOKUP),
        (AdapterCapabilities(True, True), RecoveryStrategy.LOOKUP),
    ],
)
def test_recovery_defaults_to_conservative_policy(
    capabilities: AdapterCapabilities, expected: RecoveryStrategy
) -> None:
    assert recovery_strategy(capabilities) == expected


@pytest.mark.parametrize("status", [OperationStatus.SUCCEEDED, OperationStatus.REJECTED])
def test_terminal_outcomes_cannot_be_reopened(status: OperationStatus) -> None:
    assert not any(can_transition(status, target) for target in OperationStatus)


def test_unknown_cannot_return_directly_to_execution() -> None:
    assert can_transition(OperationStatus.EXECUTING, OperationStatus.UNKNOWN)
    assert can_transition(OperationStatus.UNKNOWN, OperationStatus.RECONCILING)
    assert can_transition(OperationStatus.UNKNOWN, OperationStatus.MANUAL_REVIEW)
    assert not can_transition(OperationStatus.UNKNOWN, OperationStatus.EXECUTING)
    assert not can_transition(OperationStatus.RECONCILING, OperationStatus.EXECUTING)
    assert not can_transition(OperationStatus.MANUAL_REVIEW, OperationStatus.EXECUTING)
    assert can_transition(OperationStatus.RECONCILING, OperationStatus.SUCCEEDED)
