"""Pruebas de Fase 2 (PLAN_ATENCION_ROBUSTA.md): caché estática, ARM caído y errores de contrato."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from nova.arm.client import (
    ArmApiError,
    ArmOrderSystem,
    ArmStaticCache,
    ArmUnavailableError,
    clear_static_cache,
)
from nova.arm.schemas import (
    Hallazgo,
    MetodosPagoItem,
    Producto,
    Qr,
    SalidaInformacionNegocio,
)
from nova.execution.arm_tools import tool_buscar_catalogo
from nova.execution.commerce_flow import normalize
from nova.execution.output_verifier import extract_monetary_amounts
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class _ToggleArm:
    """ARM simulado que se puede apagar y volver a encender entre turnos."""

    def __init__(self) -> None:
        self.down = False

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return SalidaInformacionNegocio(
            nombre="Ferretería Resiliente",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. Libertad 321",
            ubicacionLink="",
            horarioTexto="Lunes a sábado 08:00 a 18:00",
            recojoDireccion="Av. Libertad 321",
            recojoHorario="Lunes a sábado 08:00 a 18:00",
            metodosPago=[
                MetodosPagoItem(
                    tipo="qr",
                    nombre="QR Banco Unión",
                    detalle="Titular Ferretería Resiliente · Cta 100055667788",
                )
            ],
            qr=Qr(mime="image/png", base64="iVBORw0KGgo=", vigenteHasta="2027-12-31"),
        )

    async def search_policies(
        self, *, tenant_id: str, query: str, k: int = 3
    ) -> list[Hallazgo]:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return [
            Hallazgo(
                id=1,
                fuenteId=1,
                titulo="Política de cambios",
                texto="Los cambios se aceptan dentro de los 7 días con boleta.",
                puntaje=0.95,
            )
        ]

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Producto]:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return [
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

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Any]:
        if self.down:
            raise ArmUnavailableError("ARM apagado")
        return []


class _RuleOnlyGateway:
    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        return ChatResponse(content="{", model_used=model or "stub", used_fallback=False)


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


async def test_arm_down_serves_cached_hours_and_policies_never_payments_and_resumes() -> None:
    """Criterio de cierre de Fase 2 (PLAN_ATENCION_ROBUSTA.md)."""
    clear_static_cache()
    arm = _ToggleArm()
    graph = build_nova_graph(
        gateway=_RuleOnlyGateway(),  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        arm=arm,  # type: ignore[arg-type]
    )
    tenant = "ferreteria-resiliente-f2"

    # 1. Calentar caché estática con el ARM encendido
    await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id="f2-conv",
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-0",
        user_input="hola",
    )
    await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id="f2-conv",
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-0b",
        user_input="¿cuál es su política de cambios?",
    )

    # 2. Apagar el ARM
    arm.down = True

    # 2a. Horario y dirección siguen respondiendo desde caché
    r_hours = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id="f2-conv",
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-1",
        user_input="¿cuál es el horario?",
    )
    assert "08:00 a 18:00" in r_hours["reply_text"]

    r_pol = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id="f2-conv",
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-2",
        user_input="¿cuál es su política de cambios?",
    )
    assert "7 días" in r_pol["reply_text"]

    # 2b. Cuentas de pago y QR NO salen de caché
    r_pay = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id="f2-conv",
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-3",
        user_input="¿cómo puedo pagar?",
    )
    assert "100055667788" not in r_pay["reply_text"]
    assert r_pay["outbound_image"] is None

    # 2c. Preguntar un precio dos veces con ARM apagado -> dos respuestas distintas sin cifras
    arm_fail_conv = "f2-prices"
    r_p1 = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id=arm_fail_conv,
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-4",
        user_input="¿cuánto cuestan las bisagras?",
    )
    r_p2 = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id=arm_fail_conv,
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-5",
        user_input="¿y cuánto cuesta el martillo?",
    )
    assert normalize(r_p1["reply_text"]) != normalize(r_p2["reply_text"])
    assert extract_monetary_amounts(r_p1["reply_text"]) == []
    assert extract_monetary_amounts(r_p2["reply_text"]) == []
    assert "bisagra" in r_p1["reply_text"].lower()
    assert r_p1["ancla"] is not None
    assert r_p2["arm_fail_count"] == 2

    # 3. Encender el ARM -> la charla retoma normalmente y limpia arm_fail_count
    arm.down = False
    r_back = await run_agent_turn(
        graph,
        tenant_id=tenant,
        conversation_id=arm_fail_conv,
        customer_id="u1",
        resource_id="wa:+59170000002",
        message_id="f2-6",
        user_input="¿tienen bisagras?",
    )
    assert 'Bisagra 3"' in r_back["reply_text"] and "12.00" in r_back["reply_text"]
    assert r_back["arm_fail_count"] == 0

    clear_static_cache()


async def test_arm_contract_violation_and_4xx_handling() -> None:
    """§2.3: Respuesta fuera de contrato -> ArmUnavailableError; 4xx -> ArmApiError sin reintento."""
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
        result = await tool_buscar_catalogo(arm, tenant_id="t", query="candado")
    assert result.unavailable and not result.ok
