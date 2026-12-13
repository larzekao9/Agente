"""El rubro y el delivery que configura el dueño cambian lo que dice el agente."""

import pytest

from nova.arm.schemas import SalidaInformacionNegocio
from nova.execution.brain import system_prompt
from nova.execution.business import NO_DELIVERY_REPLY, delivery_offered
from nova.execution.postsale_flow import policy_answer


class _Arm:
    def __init__(self, delivery: bool) -> None:
        self.delivery = delivery

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Tienda",
            rubro="Ropa",
            delivery=self.delivery,
            direccion="",
            ubicacionLink="",
            horarioTexto="",
            recojoDireccion="",
            recojoHorario="",
            metodosPago=[],
            qr=None,
        )


def test_prompt_usa_el_rubro() -> None:
    assert "rubro «Ropa»" in system_prompt("Ropa")
    assert "ferreter" not in system_prompt("").split("Ejemplos:")[0]
    assert "{negocio}" not in system_prompt("")


@pytest.mark.asyncio
async def test_sin_delivery_lo_dice() -> None:
    out = await policy_answer(_Arm(False), "t", "¿hacen envíos?")  # type: ignore[arg-type]
    assert out.reply_text == NO_DELIVERY_REPLY
    assert await delivery_offered(_Arm(True), "t")  # type: ignore[arg-type]
    assert not await delivery_offered(_Arm(False), "t")  # type: ignore[arg-type]
