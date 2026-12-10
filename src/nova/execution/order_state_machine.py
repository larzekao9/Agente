"""Capa 5: Máquina de estados de pedidos (§7) con separación estricta agente vs. humano."""

from enum import StrEnum
from typing import Literal

ActorRole = Literal["agent", "human", "system"]


class OrderStatus(StrEnum):
    """Estados oficiales del ciclo de vida de un pedido (§7)."""

    BORRADOR = "borrador"
    CONFIRMADO_POR_CLIENTE = "confirmado_por_cliente"
    ESPERANDO_PAGO = "esperando_pago"
    COMPROBANTE_RECIBIDO = "comprobante_recibido"
    EN_REVISION = "en_revision"
    PAGADO = "pagado"
    RECHAZADO = "rechazado"
    EXPIRADO = "expirado"
    CANCELADO = "cancelado"
    EN_PREPARACION = "en_preparacion"
    DESPACHADO = "despachado"
    LISTO_PARA_RECOJO = "listo_para_recojo"
    ENTREGADO = "entregado"


class InvalidStateTransitionError(ValueError):
    """Se intentó una transición no permitida por la máquina de estados."""


class UnauthorizedStateTransitionError(PermissionError):
    """Un actor (por ejemplo el agente) intentó una transición reservada a personas."""


ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.BORRADOR: frozenset(
        {
            OrderStatus.CONFIRMADO_POR_CLIENTE,
            OrderStatus.CANCELADO,
            OrderStatus.EXPIRADO,
        }
    ),
    OrderStatus.CONFIRMADO_POR_CLIENTE: frozenset(
        {
            OrderStatus.ESPERANDO_PAGO,
            OrderStatus.BORRADOR,
            OrderStatus.CANCELADO,
            OrderStatus.EXPIRADO,
        }
    ),
    OrderStatus.ESPERANDO_PAGO: frozenset(
        {
            OrderStatus.COMPROBANTE_RECIBIDO,
            OrderStatus.EXPIRADO,
            OrderStatus.CANCELADO,
        }
    ),
    OrderStatus.COMPROBANTE_RECIBIDO: frozenset(
        {
            OrderStatus.EN_REVISION,
            OrderStatus.CANCELADO,
        }
    ),
    OrderStatus.EN_REVISION: frozenset(
        {
            OrderStatus.PAGADO,
            OrderStatus.RECHAZADO,
            OrderStatus.CANCELADO,
        }
    ),
    OrderStatus.RECHAZADO: frozenset(
        {
            OrderStatus.ESPERANDO_PAGO,
            OrderStatus.CANCELADO,
        }
    ),
    OrderStatus.PAGADO: frozenset(
        {
            OrderStatus.EN_PREPARACION,
            OrderStatus.CANCELADO,
        }
    ),
    OrderStatus.EN_PREPARACION: frozenset(
        {
            OrderStatus.DESPACHADO,
            OrderStatus.LISTO_PARA_RECOJO,
        }
    ),
    OrderStatus.DESPACHADO: frozenset({OrderStatus.ENTREGADO}),
    OrderStatus.LISTO_PARA_RECOJO: frozenset({OrderStatus.ENTREGADO}),
    OrderStatus.ENTREGADO: frozenset(),
    OrderStatus.EXPIRADO: frozenset(),
    OrderStatus.CANCELADO: frozenset(),
}

# Regla innegociable (RF-04, RF-15): Nova NUNCA confirma ni rechaza un pago.
HUMAN_ONLY_TARGET_STATES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.PAGADO,
        OrderStatus.RECHAZADO,
    }
)

MODIFIABLE_ORDER_STATES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.BORRADOR,
        OrderStatus.CONFIRMADO_POR_CLIENTE,
    }
)


def validate_transition(
    current: OrderStatus | str,
    target: OrderStatus | str,
    *,
    actor: ActorRole,
) -> OrderStatus:
    """Valida que la transición sea legal y que el actor tenga permiso para ejecutarla."""
    cur_state = OrderStatus(current)
    tgt_state = OrderStatus(target)

    if tgt_state in HUMAN_ONLY_TARGET_STATES and actor != "human":
        raise UnauthorizedStateTransitionError(
            f"El actor '{actor}' no tiene permiso para cambiar un pedido a '{tgt_state.value}'. "
            "Solo una persona desde el panel puede aprobar o rechazar pagos."
        )

    allowed = ALLOWED_TRANSITIONS.get(cur_state, frozenset())
    if tgt_state not in allowed:
        raise InvalidStateTransitionError(
            f"Transición inválida: '{cur_state.value}' -> '{tgt_state.value}'"
        )

    return tgt_state
