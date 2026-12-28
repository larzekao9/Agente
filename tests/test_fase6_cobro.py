"""Pruebas de Fase 6: ayuda para pagar, reclamos y límites de los guiones de cobro."""

from __future__ import annotations

from typing import Any

import pytest

from nova.agente.cerebro import turno_con_herramientas
from nova.arm.schemas import Pedido
from tests.apoyo_fusion import AJUSTES, IA, ArmFisico
from tests.test_agente_herramientas import texto


def _pedido(
    codigo: str = "P-100",
    *,
    pago: str = "pendiente",
    delivery_estado: str | None = None,
) -> Pedido:
    data: dict[str, Any] = {
        "codigo": codigo,
        "estado": "creado",
        "pedidoEstado": "creado",
        "situacion": "Pendiente de pago",
        "pagoEstado": pago,
        "tipoEntrega": "delivery" if delivery_estado else "recojo",
        "zona": None,
        "entrega": "por_preparar",
        "total_bs": 180.0,
        "items": [
            {
                "productoId": "T-1",
                "nombre": "Taladro inalámbrico 18V",
                "cantidad": 1,
                "precio_unitario_bs": 180.0,
            }
        ],
    }
    if delivery_estado:
        data["delivery"] = {
            "estado": delivery_estado,
            "costoEnvioBs": 20.0,
            "faltan": [],
            "transportista": None,
            "modalidadPago": None,
        }
    return Pedido.model_validate(data)


async def _correr(
    arm: ArmFisico,
    ia: IA,
    user_input: str,
    *,
    transcript: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return await turno_con_herramientas(
        gateway=ia,
        arm=arm,
        settings=AJUSTES,
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="wamid.f6",
        user_input=user_input,
        transcript=transcript or [],
        related_past=[],
        customer_context="",
        topic_state={},
    )


@pytest.mark.asyncio
async def test_no_quiere_entrar_la_foto_primera_vez_pasos_segunda_vez_persona() -> None:
    """«No quiere entrar la foto» con 1 pedido abierto: pasos; la segunda vez, persona."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100")]
    arm.info = {"qr": {"base64": "QQ==", "mime": "image/png", "vigenteHasta": "2027-01-01"}}
    ia = IA()

    r1 = await _correr(arm, ia, "En galería está la foto del QR y no quiere entrar")
    assert ia.llamadas == 0
    assert "app de su banco" in r1["reply_text"]
    assert r1["handoff_requested"] is False

    r2 = await _correr(
        arm,
        ia,
        "Sigo intentando y la foto no me deja pagar",
        transcript=[{"role": "assistant", "content": r1["reply_text"]}],
    )
    assert ia.llamadas == 0
    assert r2["handoff_requested"] is True
    assert len(arm.personas) == 1


@pytest.mark.asyncio
async def test_dos_pedidos_sin_pagar_no_actua_ningun_guion() -> None:
    """Con dos pedidos abiertos, los guiones no actúan y decide el modelo."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100"), _pedido("P-101")]
    arm.info = {"qr": {"base64": "QQ==", "mime": "image/png", "vigenteHasta": "2027-01-01"}}
    ia = IA(texto("Tiene dos pedidos pendientes: P-100 y P-101. ¿Cuál desea pagar primero?"))

    res = await _correr(arm, ia, "Quiero pagar")
    assert ia.llamadas == 1
    assert "P-100" in res["reply_text"]


@pytest.mark.asyncio
async def test_quiero_pagar_con_envio_cotizado_no_manda_qr_del_pedido() -> None:
    """Si el envío espera pago (`por_pagar`), «quiero pagar» llega al modelo."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100"), _pedido("P-200", pago="pagado", delivery_estado="por_pagar")]
    arm.info = {"qr": {"base64": "QQ==", "mime": "image/png", "vigenteHasta": "2027-01-01"}}
    ia = IA(texto("¿Desea pagar el envío de P-200 o el pedido P-100?"))

    res = await _correr(arm, ia, "Quiero pagar")
    assert ia.llamadas == 1
    assert res["outbound_image"] is None


@pytest.mark.asyncio
async def test_qr_vencido_o_ausente_no_lo_menciona_y_muestra_metodos() -> None:
    """Sin QR disponible (`info.qr is None`), no menciona QR y muestra metodosPago."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100")]
    arm.info = {
        "qr": None,
        "metodosPago": [
            {"tipo": "efectivo", "nombre": "Efectivo", "detalle": "Pago en tienda al recoger"}
        ],
    }
    ia = IA()

    res = await _correr(arm, ia, "Quiero pagar")
    assert ia.llamadas == 0
    assert res["outbound_image"] is None
    assert "qr" not in res["reply_text"].lower()
    assert "efectivo" in res["reply_text"].lower()


@pytest.mark.asyncio
async def test_puedo_pagar_en_efectivo_llega_al_modelo_con_metodos() -> None:
    """«¿Puedo pagar en efectivo?» no lo intercepta el guion de QR; llega al modelo."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100")]
    arm.info = {
        "qr": {"base64": "QQ==", "mime": "image/png", "vigenteHasta": "2027-01-01"},
        "metodosPago": [
            {"tipo": "efectivo", "nombre": "Efectivo", "detalle": "Efectivo al recoger en tienda"}
        ],
    }
    ia = IA(texto("Sí, puede pagar en efectivo al recoger en tienda."))

    res = await _correr(arm, ia, "¿Puedo pagar en efectivo?")
    assert ia.llamadas == 1
    assert "efectivo" in res["reply_text"].lower()


@pytest.mark.asyncio
async def test_no_gracias_despues_de_algo_mas_no_cancela_el_pedido() -> None:
    """«No gracias» tras «¿algo más?» no cancela el pedido abierto."""
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-100")]
    ia = IA(texto("Perfecto, quedamos atentos a su comprobante. ¡Hasta pronto!"))

    res = await _correr(
        arm,
        ia,
        "No gracias",
        transcript=[{"role": "assistant", "content": "¿Le ayudo con algo más?"}],
    )
    assert arm.cancelados == []
    assert "hasta pronto" in res["reply_text"].lower()
