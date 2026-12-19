"""Trusted application boundary for explicitly scoped external operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from cryptography.exceptions import InvalidTag

from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.authorization import ActionSource, authorize_persisted, fence_customer_action
from nova.operations.contracts import OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome, execute_protected
from nova.operations.repository import Connection, OperationConflict, OperationRecord
from nova.operations.request_store import RequestProtector, load_result


class OperationAdapter(Protocol):
    async def dispatch(
        self, identity: OperationIdentity, key: str, payload: bytes
    ) -> ConfirmedOutcome: ...


class OperationGateway:
    def __init__(
        self,
        adapters: Mapping[tuple[str, str], OperationAdapter],
        protector: RequestProtector,
        source: ActionSource,
        *,
        settings: Settings | None = None,
        dispatch_timeout: float = 30,
        equivalent_operation_types: tuple[str, ...] = (),
    ) -> None:
        self._adapters = dict(adapters)
        self._protector = protector
        self._source = source
        self._settings = settings
        self._dispatch_timeout = dispatch_timeout
        self._equivalent = equivalent_operation_types

    async def execute(
        self, identity: OperationIdentity, payload: bytes, *, external_key: str
    ) -> OperationRecord:
        """Authorization must resolve a persisted action, not a model assertion."""
        adapter = self._adapters.get((identity.tenant_id, identity.integration_id))
        if adapter is None or identity.tenant_id != self._source.tenant_id:
            raise PermissionError("External operation not authorized")
        async with get_db_connection(self._settings, register_pgvector=False) as conn:
            if not await authorize_persisted(conn, self._source, identity, payload, external_key):
                raise PermissionError("External operation not authorized")

        async def dispatch(key: str, original: bytes) -> ConfirmedOutcome:
            return await adapter.dispatch(identity, key, original)

        async def preclaim(conn: Connection) -> None:
            # Resolve authorization again in the same transaction as the claim,
            # against the actual persisted source, never a model assertion.
            if not await authorize_persisted(conn, self._source, identity, payload, external_key):
                raise PermissionError("External operation not authorized")
            await fence_customer_action(
                conn,
                self._source,
                identity,
                tuple(set(self._equivalent) | {identity.operation_type}),
            )

        try:
            return await execute_protected(
                identity,
                external_key=external_key,
                payload=payload,
                protector=self._protector,
                dispatch=dispatch,
                settings=self._settings,
                dispatch_timeout=self._dispatch_timeout,
                lease_seconds=max(60, int(self._dispatch_timeout) + 15),
                preclaim=preclaim,
            )
        except (InvalidTag, OperationConflict, ValueError, LookupError) as exc:
            raise OperationOutcomeUnknown("Protected operation integrity unavailable") from exc

    async def execute_result(
        self,
        identity: OperationIdentity,
        payload: bytes,
        *,
        external_key: str,
    ) -> tuple[OperationStatus, bytes]:
        """Return original encrypted terminal response, never re-dispatch unknowns."""
        record = await self.execute(identity, payload, external_key=external_key)
        if record.status not in (OperationStatus.SUCCEEDED, OperationStatus.REJECTED):
            raise OperationOutcomeUnknown("External operation not terminal")
        try:
            async with get_db_connection(self._settings, register_pgvector=False) as conn:
                result = await load_result(conn, identity, self._protector)
        except Exception as exc:
            raise OperationOutcomeUnknown("External result unavailable") from exc
        return record.status, result
