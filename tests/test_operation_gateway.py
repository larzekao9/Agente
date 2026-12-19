"""Check the application authorization boundary before any dispatch."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from nova.operations import gateway
from nova.operations.authorization import ActionSource
from nova.operations.contracts import OperationIdentity


async def test_gateway_denies_cross_tenant_and_unauthorized_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = AsyncMock()
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(gateway, "authorize_persisted", check)

    @asynccontextmanager
    async def connection(*args: object, **kwargs: object) -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(gateway, "get_db_connection", connection)
    source = ActionSource("a", 1, 2, 3, "message")
    service = gateway.OperationGateway({("a", "booking"): adapter}, AsyncMock(), source)
    with pytest.raises(PermissionError):
        await service.execute(
            OperationIdentity("b", "booking", "action", "reserve"), b"{}", external_key="key"
        )
    check.assert_not_awaited()
    with pytest.raises(PermissionError):
        await service.execute(
            OperationIdentity("a", "booking", "action", "reserve"), b"{}", external_key="key"
        )
    check.assert_awaited_once()
    adapter.dispatch.assert_not_awaited()
