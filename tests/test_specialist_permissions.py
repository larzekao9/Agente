"""Cada intención, con su especialista, solo usa operaciones del ARM que tiene permitidas."""

from typing import Any

import pytest

from nova.arm.schemas import SalidaInformacionNegocio
from nova.execution.nlu_nlg import IntentItem, UnderstoodTurn, collect_turn_facts
from nova.execution.postsale_flow import handle_postsale_turn
from nova.execution.scoped_arm import METHOD_TOOLS, ScopedOrderSystem
from nova.orchestration.graph import INTENT_SPECIALIST, owned_intent

MESSAGES = [
    "hola",
    "cuanto cuesta el taladro",
    "quiero 2 taladros",
    "tienen delivery?",
    "cual es la politica de devoluciones",
    "cual es la politica de envios",
    "puedo cancelar mi pedido?",
    "quiero devolver el envio",
    "se puede devolver con delivery?",
    "cancela mi pedido P-0001",
    "donde esta mi pedido",
    "lo pago al repartidor",
    "mi direccion es calle Sucre 12, cel 70000000",
    "ya pague",
    "horario",
    "como pago",
    "pasame el qr",
]


class _Arm:
    """ARM mínimo: responde vacío a cualquier operación."""

    def __getattr__(self, name: str) -> Any:
        if name not in METHOD_TOOLS:
            raise AttributeError(name)

        async def call(**_: Any) -> Any:
            if name in {"get_business_info", "get_public_info"}:
                return SalidaInformacionNegocio.model_construct(
                    nombre="X",
                    delivery=True,
                    horarioTexto="",
                    recojoHorario="",
                    direccion="",
                    recojoDireccion="",
                    ubicacionLink="",
                    metodosPago=[],
                    qr=None,
                )
            return []

        return call


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("intent", sorted(INTENT_SPECIALIST))
async def test_each_specialist_stays_in_its_operations(intent: str, message: str) -> None:
    owned = owned_intent(intent, message)  # type: ignore[arg-type]
    await collect_turn_facts(
        ScopedOrderSystem(_Arm(), INTENT_SPECIALIST[owned], []),
        understood=UnderstoodTurn(intents=[IntentItem(intent=owned, query=message)]),
        tenant_id="t",
        resource_id="r",
        message_id="m",
        text=message,
        pending_cart=None,
        pending_action=None,
    )


@pytest.mark.parametrize("message", MESSAGES)
async def test_postsale_replies_stay_in_postsale_operations(message: str) -> None:
    await handle_postsale_turn(
        ScopedOrderSystem(_Arm(), "postventa", []),
        tenant_id="t",
        resource_id="r",
        message_id="m",
        text=message,
        pending_action=None,
        has_pending_cart=False,
    )


def test_cancel_request_belongs_to_postsale() -> None:
    assert owned_intent("politica", "puedo cancelar mi pedido?") == "cancelar"
    assert owned_intent("politica", "cual es la politica de devoluciones") == "politica"
