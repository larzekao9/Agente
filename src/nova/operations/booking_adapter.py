"""Reference HTTP booking adapter for a separately operated reservation service."""

from __future__ import annotations

import httpx

from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.repository import RecoveryCandidate


class BookingHTTPAdapter:
    """The service must implement tenant-scoped POST and authoritative GET by key."""

    def __init__(self, client: httpx.AsyncClient, tenant_id: str, integration_id: str) -> None:
        self._client = client
        self._tenant = tenant_id
        self._integration = integration_id

    @property
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(status_lookup=True)

    def _check(self, identity: OperationIdentity) -> None:
        if (
            identity.tenant_id != self._tenant
            or identity.integration_id != self._integration
            or identity.operation_type != "reserve"
        ):
            raise PermissionError("Booking operation outside adapter scope")

    def _outcome(self, response: httpx.Response, key: str) -> ConfirmedOutcome:
        response.raise_for_status()
        data = response.json()
        if data["tenant_id"] != self._tenant or data["key"] != key:
            raise ValueError("Booking evidence scope mismatch")
        evidence = data["evidence_ref"]
        if not isinstance(evidence, str):
            raise ValueError("Invalid booking evidence")
        return ConfirmedOutcome(OperationStatus(data["status"]), evidence, response.content)

    async def dispatch(
        self, identity: OperationIdentity, key: str, payload: bytes
    ) -> ConfirmedOutcome:
        self._check(identity)
        response = await self._client.post(
            "/reservations",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": key,
                "X-Tenant-Id": self._tenant,
            },
        )
        return self._outcome(response, key)

    async def lookup(self, candidate: RecoveryCandidate) -> ConfirmedOutcome | None:
        self._check(candidate.identity)
        response = await self._client.get(
            "/reservations/by-key",
            params={"key": candidate.external_key},
            headers={"X-Tenant-Id": self._tenant},
        )
        if response.status_code == 404:
            return None
        return self._outcome(response, candidate.external_key)
