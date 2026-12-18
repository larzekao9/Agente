"""Destino humano de prueba (Agente #10): registra los avisos y puede fallar a pedido."""

from __future__ import annotations

from typing import Any

from nova.security.human_destination import HumanDestinationUnavailable


class FakeHumanDestination:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    async def request(
        self, *, tenant_id: str, resource_id: str, summary: str, message_id: str
    ) -> None:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "resource_id": resource_id,
                "summary": summary,
                "message_id": message_id,
            }
        )
        if self.fail:
            raise HumanDestinationUnavailable("destino caído")
