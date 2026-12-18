"""Adaptador del destino humano para el ARM: tarea `atencion_cliente` por `pedirPersona`."""

from __future__ import annotations

from nova.arm.client import ArmApiError, ArmUnavailableError, OrderSystem
from nova.security.human_destination import HumanDestinationUnavailable


class ArmHumanDestination:
    def __init__(self, arm: OrderSystem) -> None:
        self._arm = arm

    async def request(
        self, *, tenant_id: str, resource_id: str, summary: str, message_id: str
    ) -> None:
        try:
            await self._arm.request_human(
                tenant_id=tenant_id,
                resource_id=resource_id,
                resumen=summary,
                kapso_message_id=message_id,
            )
        except (ArmUnavailableError, ArmApiError) as exc:
            raise HumanDestinationUnavailable("El ARM no confirmó el aviso") from exc
