"""Pruebas unitarias de Fase 4: máquina de estados, verificador de cifras y registro de tools."""

import pytest

from nova.execution.order_state_machine import (
    InvalidStateTransitionError,
    OrderStatus,
    UnauthorizedStateTransitionError,
    validate_transition,
)
from nova.execution.output_verifier import verify_output_text
from nova.execution.tool_registry import HUMAN_ONLY_TOOLS, is_tool_allowed_for_specialist


def test_order_state_machine_blocks_agent_from_confirming_payment() -> None:
    # Transición válida para agente hasta en_revision
    assert (
        validate_transition(OrderStatus.BORRADOR, OrderStatus.CONFIRMADO_POR_CLIENTE, actor="agent")
        == OrderStatus.CONFIRMADO_POR_CLIENTE
    )
    assert (
        validate_transition(
            OrderStatus.COMPROBANTE_RECIBIDO, OrderStatus.EN_REVISION, actor="agent"
        )
        == OrderStatus.EN_REVISION
    )

    # Agente NUNCA puede pasar a pagado ni rechazado (RF-04, RF-15)
    with pytest.raises(UnauthorizedStateTransitionError):
        validate_transition(OrderStatus.EN_REVISION, OrderStatus.PAGADO, actor="agent")

    with pytest.raises(UnauthorizedStateTransitionError):
        validate_transition(OrderStatus.EN_REVISION, OrderStatus.RECHAZADO, actor="agent")

    # Solo un humano puede aprobar o rechazar
    assert (
        validate_transition(OrderStatus.EN_REVISION, OrderStatus.PAGADO, actor="human")
        == OrderStatus.PAGADO
    )
    assert (
        validate_transition(OrderStatus.EN_REVISION, OrderStatus.RECHAZADO, actor="human")
        == OrderStatus.RECHAZADO
    )

    # Transición ilegal rechazada
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(OrderStatus.BORRADOR, OrderStatus.DESPACHADO, actor="human")


def test_output_verifier_enforces_db_numbers_and_forbidden_phrases() -> None:
    authorized = {3500, 500, 4000}

    # Cifras exactas de BD -> ok
    ok_res = verify_output_text(
        "Tu mochila cuesta USD 35.00 más envío USD 5.00. Total: USD 40.00.",
        authorized_cents=authorized,
    )
    assert ok_res.ok is True
    assert ok_res.violations == []

    # Cifra inventada por el modelo (USD 25.00 no está en authorized) -> rechazada
    bad_num = verify_output_text(
        "Te lo dejo en USD 25.00 con envío gratis.",
        authorized_cents=authorized,
    )
    assert bad_num.ok is False
    assert "ungrounded_monetary_amount" in bad_num.violations
    assert "25.00" in bad_num.unauthorized_amounts

    # Recomendación de competencia -> rechazada
    bad_comp = verify_output_text("Te recomiendo Olva para envíos rápidos.")
    assert bad_comp.ok is False
    assert "competitor_recommendation" in bad_comp.violations

    # Promesa de descuento no autorizada -> rechazada
    bad_disc = verify_output_text("Te doy un descuento especial hoy.")
    assert bad_disc.ok is False
    assert "unauthorized_discount_promise" in bad_disc.violations

    # Confirmación de pago por agente -> rechazada
    bad_pay = verify_output_text("Tu pago ha sido confirmado, ya enviamos tu pedido.")
    assert bad_pay.ok is False
    assert "unauthorized_payment_confirmation" in bad_pay.violations


def test_tool_registry_whitelist_and_human_only_tools() -> None:
    for human_tool in HUMAN_ONLY_TOOLS:
        for spec in ("atencion", "ventas", "pagos", "postventa", "handoff"):
            assert is_tool_allowed_for_specialist(human_tool, spec) is False  # type: ignore[arg-type]

    assert is_tool_allowed_for_specialist("crear_pedido", "ventas") is True
    assert is_tool_allowed_for_specialist("crear_pedido", "atencion") is False
    assert is_tool_allowed_for_specialist("registrar_comprobante", "pagos") is True
    assert is_tool_allowed_for_specialist("registrar_comprobante", "ventas") is False
