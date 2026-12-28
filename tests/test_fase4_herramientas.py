"""Pruebas de Fase 4: validación a medida, IDs reales del catálogo, QR devuelto y timeout."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from nova.agente import herramientas
from nova.agente.herramientas import TOOLS, Turno, a_medida, ejecutar
from nova.arm.schemas import Pedido, Producto
from nova.execution.receipt_extractor import ExtractedReceipt
from tests.apoyo_fusion import ArmFisico


def _turno_base(arm: ArmFisico, **extra: Any) -> Turno:
    return Turno(
        arm=arm,
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="wamid.f4",
        texto_cliente=extra.pop("texto_cliente", "quiero 2 para recojo, soy Ana"),
        carrito=None,
        pendiente=None,
        resumen_previo=False,
        charla_cliente=extra.pop("charla_cliente", "quiero 2 para recojo, soy Ana"),
        **extra,
    )


def test_siguen_las_23_herramientas() -> None:
    assert len(TOOLS) == 23


def test_a_medida_convierte_cantidad_en_letras_y_rechaza_decimal() -> None:
    """«dos» se convierte en 2; 1.5 devuelve un error legible."""
    limpio, mal = a_medida("cotizar", {"items": [{"producto_id": "PL-001", "cantidad": "dos"}]})
    assert mal == []
    assert limpio["items"][0]["cantidad"] == 2

    _, mal_dec = a_medida("cotizar", {"items": [{"producto_id": "PL-001", "cantidad": 1.5}]})
    assert any("entero" in m for m in mal_dec)


@pytest.mark.asyncio
async def test_ids_del_catalogo_llegan_en_su_forma_real_incluso_en_minusculas() -> None:
    """pl-001 y PL-001 llegan al ARM con el id real del catálogo (también en minúsculas)."""
    arm = ArmFisico()
    arm.catalogo = [
        Producto.model_validate(
            {
                "id": "llave-media",
                "nombre": "Llave de paso 1/2",
                "categoria": "Plomería",
                "precio_bs": 45.0,
                "stock": 10,
                "descripcion": "Bronce",
                "marca": "",
                "precio_mayoreo_desde_unidades": 0,
                "atributos": {},
            }
        ),
        Producto.model_validate(
            {
                "id": "PL-001",
                "nombre": "Plancha a vapor",
                "categoria": "Hogar",
                "precio_bs": 180.0,
                "stock": 5,
                "descripcion": "Vapor",
                "marca": "",
                "precio_mayoreo_desde_unidades": 0,
                "atributos": {},
            }
        ),
    ]
    capturado: list[Any] = []
    orig_quote = arm.quote_cart

    async def spy_quote(**kw: Any) -> Any:
        capturado.append(kw["items"])
        return await orig_quote(**kw)

    arm.quote_cart = spy_quote  # type: ignore[method-assign]
    t = _turno_base(arm)

    r1 = json.loads(
        await ejecutar(
            t,
            "cotizar",
            {"items": [{"producto_id": "LLAVE-MEDIA", "cantidad": 1}], "entrega": "recojo"},
        )
    )
    assert "error" not in r1
    assert capturado[-1] == [("llave-media", 1)]

    r2 = json.loads(
        await ejecutar(
            t,
            "cotizar",
            {"items": [{"producto_id": "pl-001", "cantidad": 1}], "entrega": "recojo"},
        )
    )
    assert "error" not in r2
    assert capturado[-1] == [("PL-001", 1)]


@pytest.mark.asyncio
async def test_comparacion_de_productos_repetidos_usa_misma_forma() -> None:
    """Si un pedido abierto tiene `pl-001`, armar_pedido con `PL-001` detecta el repetido."""
    arm = ArmFisico()
    arm.catalogo = [
        Producto.model_validate(
            {
                "id": "pl-001",
                "nombre": "Plancha a vapor",
                "categoria": "Hogar",
                "precio_bs": 180.0,
                "stock": 5,
                "descripcion": "Vapor",
                "marca": "",
                "precio_mayoreo_desde_unidades": 0,
                "atributos": {},
            }
        )
    ]
    pedido = Pedido.model_validate(
        {
            "codigo": "P-300",
            "estado": "creado",
            "pedidoEstado": "creado",
            "situacion": "Pendiente de pago",
            "pagoEstado": "pendiente",
            "tipoEntrega": "recojo",
            "zona": None,
            "entrega": "por_preparar",
            "total_bs": 180.0,
            "items": [
                {
                    "productoId": "pl-001",
                    "nombre": "Plancha a vapor",
                    "cantidad": 1,
                    "precio_unitario_bs": 180.0,
                }
            ],
        }
    )
    t = _turno_base(arm)
    t.pedidos_abiertos = herramientas.pedidos_abiertos([pedido])
    salida = json.loads(
        await ejecutar(
            t,
            "armar_pedido",
            {
                "items": [{"producto_id": "PL-001", "cantidad": 1}],
                "entrega": "recojo",
                "nombre": "Ana",
            },
        )
    )
    assert "error" in salida
    assert "P-300" in salida["error"]


@pytest.mark.asyncio
async def test_qr_devuelto_no_crea_comprobante_en_arm() -> None:
    """Monto 0 y sin número de operación: es el QR devuelto, no se registra en el ARM."""
    arm = ArmFisico()

    class ExtractorQR:
        async def extract(self, _foto: bytes) -> ExtractedReceipt:
            return ExtractedReceipt(
                amount_cents=0,
                operation_number=None,
                bank=None,
                date=None,
                confidence=0.9,
            )

    t = _turno_base(arm, foto=b"\xff\xd8\xff", tipo_foto="comprobante", extractor=ExtractorQR())
    salida = json.loads(await ejecutar(t, "registrar_comprobante", {}))
    assert "error" in salida
    assert t.tipo_foto == "qr"
    assert arm.comprobantes == []


@pytest.mark.asyncio
async def test_lectura_lenta_registra_comprobante_sin_datos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si la lectura supera el plazo, el comprobante se registra igual sin datos leídos."""
    monkeypatch.setattr(herramientas, "SEGUNDOS_LECTURA_FOTO", 0.05)
    arm = ArmFisico()

    class ExtractorLento:
        async def extract(self, _foto: bytes) -> ExtractedReceipt:
            await asyncio.sleep(1.0)
            return ExtractedReceipt(amount_cents=10000, operation_number="OP-1")

    t = _turno_base(arm, foto=b"\xff\xd8\xff", tipo_foto="comprobante", extractor=ExtractorLento())
    salida = json.loads(await ejecutar(t, "registrar_comprobante", {}))
    assert salida["registrado"] is True
    assert len(arm.comprobantes) == 1
    assert arm.comprobantes[0].get("datos_leidos") is None


@pytest.mark.asyncio
async def test_comprobante_de_envio_se_registra_con_su_concepto() -> None:
    """Un comprobante con monto/operación válidos se registra en el ARM conservando su respuesta."""
    arm = ArmFisico()

    class ExtractorOk:
        async def extract(self, _foto: bytes) -> ExtractedReceipt:
            return ExtractedReceipt(
                is_readable=True,
                amount_cents=1500,
                operation_number="ENV-999",
                receipt_date=datetime(2026, 12, 28, tzinfo=UTC),
            )

    t = _turno_base(arm, foto=b"\xff\xd8\xff", tipo_foto="comprobante", extractor=ExtractorOk())
    salida = json.loads(await ejecutar(t, "registrar_comprobante", {}))
    assert salida["registrado"] is True
    assert len(arm.comprobantes) == 1
    datos = arm.comprobantes[0]["datos_leidos"]
    assert datos is not None
    assert datos.montoBs == 15.0
    assert datos.nroOperacion == "ENV-999"
