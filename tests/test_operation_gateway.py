"""Check the application authorization boundary before any dispatch."""

from unittest.mock import AsyncMock

import pytest

from nova.operations import gateway
from nova.operations.contracts import OperationIdentity


async def test_gateway_denies_cross_tenant_and_unauthorized_actions() -> None:
    adapter = AsyncMock()
    authorize = AsyncMock(return_value=False)
    service = gateway.OperationGateway({("a", "booking"): adapter}, AsyncMock(), authorize)
    with pytest.raises(PermissionError):
        await service.execute(
            OperationIdentity("b", "booking", "action", "reserve"), b"{}", external_key="key"
        )
    authorize.assert_not_awaited()
    with pytest.raises(PermissionError):
        await service.execute(
            OperationIdentity("a", "booking", "action", "reserve"), b"{}", external_key="key"
        )
    authorize.assert_awaited_once()
    adapter.dispatch.assert_not_awaited()
