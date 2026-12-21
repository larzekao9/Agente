"""Comprobantes de prueba del simulador: cuenta del QR del negocio, monto de quien prueba."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from nova.sim import router as sim_router

QR = SimpleNamespace(
    tipo="qr",
    nombre="Pago con QR",
    detalle="QR a nombre de Casa Electro Andina S.R.L. · Cuenta N.º 000-0000000-0-00",
)
EFECTIVO = SimpleNamespace(tipo="efectivo", nombre="Efectivo", detalle="En la tienda")


def _pedido(codigo: str, total: float, pago: str, pedido: str = "creado") -> SimpleNamespace:
    return SimpleNamespace(codigo=codigo, total_bs=total, pagoEstado=pago, pedidoEstado=pedido)


class ArmFalso:
    def __init__(self, pedidos: list[Any]) -> None:
        self.pedidos = pedidos
        self.pedido_de: str | None = None

    async def get_business_info(self, *, tenant_id: str) -> Any:
        return SimpleNamespace(nombre="Casa Electro Andina", metodosPago=[EFECTIVO, QR])

    async def get_customer_order(self, *, tenant_id: str, resource_id: str) -> list[Any]:
        self.pedido_de = resource_id
        return self.pedidos


@pytest.fixture
def arm(monkeypatch: pytest.MonkeyPatch) -> ArmFalso:
    falso = ArmFalso([_pedido("P-0001", 690.0, "pagado"), _pedido("P-0002", 3600.0, "pendiente")])
    monkeypatch.setattr(sim_router.sim_session, "active_tenant", lambda _s: "electro")
    monkeypatch.setattr(sim_router, "_arm_for_tenant", lambda _s, _t: falso)
    return falso


def test_lee_titular_y_cuenta_del_qr() -> None:
    assert sim_router.datos_del_qr([EFECTIVO, QR], "X") == (
        "Casa Electro Andina S.R.L.",
        "000-0000000-0-00",
    )
    assert sim_router.datos_del_qr([EFECTIVO], "Casa Electro Andina") == ("Casa Electro Andina", "")


async def test_sugiere_el_total_del_pedido_por_pagar(arm: ArmFalso) -> None:
    datos = await sim_router.sim_comprobante_datos(phone="+591 7000 0001")
    assert datos["titular"] == "Casa Electro Andina S.R.L."
    assert datos["cuenta"] == "000-0000000-0-00"
    assert datos["sugerido"] == {"pedido": "P-0002", "monto": 3600.0}
    assert arm.pedido_de == "wa:+59170000001"


async def test_sin_pedido_por_pagar_no_sugiere_monto(arm: ArmFalso) -> None:
    arm.pedidos = [_pedido("P-0001", 690.0, "por_validar")]
    datos = await sim_router.sim_comprobante_datos(phone="+59170000001")
    assert datos["sugerido"] is None


async def test_sin_arm_conectado_avisa(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sim_router.sim_session, "active_tenant", lambda _s: "electro")
    monkeypatch.setattr(sim_router, "_arm_for_tenant", lambda _s, _t: None)
    with pytest.raises(HTTPException) as err:
        await sim_router.sim_comprobante_datos(phone=None)
    assert err.value.status_code == 409
