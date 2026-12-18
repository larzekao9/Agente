"""Trusted application boundary for explicitly scoped external operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

from nova.operations.contracts import OperationIdentity
from nova.operations.executor import ConfirmedOutcome, execute_protected
from nova.operations.repository import OperationRecord
from nova.operations.request_store import RequestProtector


class OperationAdapter(Protocol):
    async def dispatch(
        self, identity: OperationIdentity, key: str, payload: bytes
    ) -> ConfirmedOutcome: ...


class OperationGateway:
    def __init__(
        self,
        adapters: Mapping[tuple[str, str], OperationAdapter],
        protector: RequestProtector,
        authorize: Callable[[OperationIdentity, bytes], Awaitable[bool]],
    ) -> None:
        self._adapters = dict(adapters)
        self._protector = protector
        self._authorize = authorize

    async def execute(
        self, identity: OperationIdentity, payload: bytes, *, external_key: str
    ) -> OperationRecord:
        """Authorization must resolve a persisted action, not a model assertion."""
        adapter = self._adapters.get((identity.tenant_id, identity.integration_id))
        if adapter is None or not await self._authorize(identity, payload):
            raise PermissionError("External operation not authorized")

        async def dispatch(key: str, original: bytes) -> ConfirmedOutcome:
            return await adapter.dispatch(identity, key, original)

        return await execute_protected(
            identity,
            external_key=external_key,
            payload=payload,
            protector=self._protector,
            dispatch=dispatch,
        )
