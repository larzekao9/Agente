"""Pruebas de Fase 2 (PLAN_ATENCION_ROBUSTA.md): caché estática, ARM caído y errores de contrato."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from nova.agente.cerebro import turno_con_herramientas
from nova.agente.herramientas import Turno, ejecutar
from nova.arm.client import (
    ArmApiError,
    ArmOrderSystem,
    ArmStaticCache,
    ArmUnavailableError,
    clear_static_cache,
)
from nova.arm.schemas import (
    MetodosPagoItem,
    Producto,
    Qr,
    SalidaInformacionNegocio,
)
from nova.config import Settings
from nova.execution.output_verifier import extract_monetary_amounts
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto

AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")


class _ToggleArm(Arm):
    """ARM simulado que se puede apagar y volver a encender entre turnos."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.catalogo = [
            Producto(
                id="BIS-03",
                nombre='Bisagra 3"',
                marca="Stanley",
                descripcion="Bisagra de acero 3 pulgadas",
                precio_bs=12.0,
                stock=20,
                categoria="Bisagras",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            )
        ]

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return await super().get_business_info(tenant_id=tenant_id)

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Producto]:
        _ = limit
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return await super().search_catalog(tenant_id=tenant_id, query=query)

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Any]:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return []


def test_static_cache_strips_payment_accounts_and_qr_and_respects_ttl() -> None:
    cache = ArmStaticCache(ttl_seconds=3600.0)
    info = SalidaInformacionNegocio(
        nombre="Tienda X",
        rubro="Ferretería",
        delivery=True,
        direccion="Calle 1",
        ubicacionLink="",
        horarioTexto="08:00 a 18:00",
        recojoDireccion="",
        recojoHorario="",
        metodosPago=[MetodosPagoItem(tipo="qr", nombre="QR", detalle="Cta 999888777")],
        qr=Qr(mime="image/png", base64="abc=", vigenteHasta="2027-01-01"),
    )
    cache.store_business_info("t1", info)
    cached = cache.get_business_info("t1")
    assert cached is not None
    assert cached.horarioTexto == "08:00 a 18:00"
    assert cached.direccion == "Calle 1"
    # Regla §2.1: nunca se guardan cuentas de pago ni QR
    assert cached.metodosPago == []
    assert cached.qr is None

    # TTL expirado -> no devuelve datos viejos
    expired = ArmStaticCache(ttl_seconds=-1.0)
    expired.store_business_info("t1", info)
    assert expired.get_business_info("t1") is None


async def test_arm_down_never_invents_prices_or_qr_and_resumes_when_back() -> None:
    """Con el ARM apagado no inventa precios ni QR; al volver, muestra el producto real."""
    clear_static_cache()
    arm = _ToggleArm()
    arm.down = True

    # Con el ARM caído, pedir datos de pago no devuelve QR ni cuentas
    r_pay = await turno_con_herramientas(
        gateway=Claude(
            herramienta("datos_de_pago"),
            texto("En este momento el sistema no responde; ¿desea que le pase con una persona?"),
        ),
        arm=arm,
        settings=AJUSTES,
        tenant_id="ferreteria-resiliente-f2",
        resource_id="wa:+59170000002",
        message_id="f2-pay",
        user_input="¿cómo puedo pagar?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    assert r_pay["outbound_image"] is None
    assert extract_monetary_amounts(r_pay["reply_text"]) == []

    # Con el ARM caído, preguntar precios no inventa cifras
    r_price = await turno_con_herramientas(
        gateway=Claude(
            herramienta("buscar_productos", consulta="bisagra"),
            texto("No pude consultar precios ahora. ¿Le paso con una persona?"),
        ),
        arm=arm,
        settings=AJUSTES,
        tenant_id="ferreteria-resiliente-f2",
        resource_id="wa:+59170000002",
        message_id="f2-price",
        user_input="¿cuánto cuestan las bisagras?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    assert extract_monetary_amounts(r_price["reply_text"]) == []

    # Al encender el ARM, muestra el producto real con su precio
    arm.down = False
    r_back = await turno_con_herramientas(
        gateway=Claude(
            herramienta("mostrar_productos", ids=["BIS-03"]),
            texto("Aquí tiene la bisagra disponible."),
        ),
        arm=arm,
        settings=AJUSTES,
        tenant_id="ferreteria-resiliente-f2",
        resource_id="wa:+59170000002",
        message_id="f2-back",
        user_input="¿tienen bisagras?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    assert 'Bisagra 3"' in r_back["reply_text"] and "12,00" in r_back["reply_text"]
    clear_static_cache()


async def test_arm_contract_violation_and_4xx_handling() -> None:
    """§2.3: fuera de contrato -> ArmUnavailableError; 4xx -> ArmApiError sin reintento."""
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/buscarProductos"):
            # HTTP 200 pero no cumple el contrato SalidaBuscarProductos
            return httpx.Response(200, json={"campo_invalido": 123})
        return httpx.Response(
            404,
            json={"codigo": "pedido_no_existe", "error": "Pedido no encontrado"},
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        arm = ArmOrderSystem(
            base_url="http://arm.test",
            api_key="test-key",
            timeout_seconds=2.0,
            read_retries=2,
            http_client=client,
        )
        with pytest.raises(ArmUnavailableError, match="fuera de contrato"):
            await arm.search_catalog(tenant_id="t1", query="martillo")

        calls_before_4xx = calls
        with pytest.raises(ArmApiError) as exc_info:
            await arm.get_customer_order(tenant_id="t1", resource_id="wa:+59170000001")
        assert exc_info.value.status_code == 404
        assert exc_info.value.codigo == "pedido_no_existe"
        # 4xx no se reintenta
        assert calls == calls_before_4xx + 1


async def test_a_rate_limited_search_is_not_reported_as_out_of_catalog() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(429, json={"error": "límite"}))
    async with httpx.AsyncClient(transport=transport) as http:
        arm = ArmOrderSystem(
            base_url="http://arm.test", api_key="k", read_retries=0, http_client=http
        )
        t = Turno(
            arm=arm,
            tenant_id="t",
            resource_id="wa:+59170000001",
            message_id="m-429",
            texto_cliente="candado",
            carrito=None,
            pendiente=None,
            resumen_previo=False,
        )
        res = await ejecutar(t, "buscar_productos", {"consulta": "candado"})
    assert "no responde" in res.lower() or "error" in res.lower()
