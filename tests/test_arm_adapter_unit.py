"""Pruebas unitarias de Fase 2: ArmOrderSystem, herramientas ARM, idempotencia y verificador."""

import httpx
import pytest

from nova.arm.client import (
    ARM_UNAVAILABLE_FALLBACK_MESSAGE,
    ArmApiError,
    ArmOrderSystem,
    ArmUnavailableError,
    derive_idempotency_key,
)
from nova.execution.arm_tools import (
    tool_buscar_catalogo,
    tool_consultar_pedido,
    tool_cotizar_carrito,
    tool_crear_pedido,
    tool_registrar_comprobante,
)
from nova.execution.output_verifier import verify_output_text
from nova.execution.tool_registry import AGENT_TOOL_REGISTRY, is_tool_allowed_for_specialist

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf"
    b"\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_tool_registry_removed_zone_shipping_and_blocks_human_only() -> None:
    assert "calcular_envio" not in AGENT_TOOL_REGISTRY
    assert "cotizar_carrito" in AGENT_TOOL_REGISTRY
    assert is_tool_allowed_for_specialist("buscar_catalogo", "ventas") is True
    assert is_tool_allowed_for_specialist("cotizar_carrito", "ventas") is True
    assert is_tool_allowed_for_specialist("crear_pedido", "ventas") is True
    assert is_tool_allowed_for_specialist("registrar_comprobante", "pagos") is True
    for forbidden in (
        "confirmar_pago",
        "rechazar_pago",
        "aprobar_reembolso",
        "editar_precio",
        "ajustar_stock",
        "aplicar_descuento",
    ):
        assert is_tool_allowed_for_specialist(forbidden, "ventas") is False
        assert is_tool_allowed_for_specialist(forbidden, "pagos") is False


def test_derive_idempotency_key_deterministic_and_bounded() -> None:
    k1 = derive_idempotency_key("wamid.HBgM123", "crear_pedido")
    k2 = derive_idempotency_key("wamid.HBgM123", "crear_pedido")
    assert k1 == k2 == "wamid.HBgM123:crear_pedido"

    long_key = derive_idempotency_key("wamid." + "x" * 200, "crear_pedido")
    assert len(long_key) <= 128
    assert long_key.startswith("k:")


async def test_arm_retries_only_on_reads_never_on_writes() -> None:
    calls = {"read": 0, "write": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/buscarProductos"):
            calls["read"] += 1
            if calls["read"] == 1:
                return httpx.Response(503, json={"error": "temporal"})
            return httpx.Response(200, json={"productos": []})
        if request.url.path.endswith("/crearPedido"):
            calls["write"] += 1
            return httpx.Response(503, json={"error": "temporal"})
        return httpx.Response(404, json={"codigo": "operacion_no_encontrada", "error": "no"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    arm = ArmOrderSystem(
        base_url="http://arm.local",
        api_key="arm_live_test",
        read_retries=2,
        http_client=client,
    )

    # Lectura reintenta y se recupera en el 2.º intento
    prods = await arm.search_catalog(tenant_id="ferreteria-prueba", query="martillo")
    assert prods == []
    assert calls["read"] == 2

    # Escritura NO reintenta automáticamente
    with pytest.raises(ArmUnavailableError):
        await arm.create_order(
            tenant_id="ferreteria-prueba",
            resource_id="wa:+59170000001",
            items=[("MART-01", 1)],
            delivery_type="recojo",
            kapso_message_id="wamid.1",
        )
    assert calls["write"] == 1
    await client.aclose()


async def test_arm_tools_neutral_fallback_when_arm_down() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
    arm = ArmOrderSystem(
        base_url="http://127.0.0.1:59999",
        api_key="arm_live_test",
        read_retries=0,
        http_client=client,
    )

    r_cat = await tool_buscar_catalogo(arm, tenant_id="ferreteria-prueba", query="martillo")
    assert r_cat.ok is False and r_cat.unavailable is True
    assert r_cat.reply_text == ARM_UNAVAILABLE_FALLBACK_MESSAGE
    assert verify_output_text(
        r_cat.reply_text, authorized_amounts_bs=set(), authorized_order_codes=set()
    ).ok

    r_ped = await tool_crear_pedido(
        arm,
        tenant_id="ferreteria-prueba",
        resource_id="wa:+59170000001",
        items=[("MART-01", 1)],
        delivery_type="recojo",
        kapso_message_id="wamid.down.1",
    )
    assert r_ped.ok is False and r_ped.unavailable is True
    assert r_ped.reply_text == ARM_UNAVAILABLE_FALLBACK_MESSAGE

    r_est = await tool_consultar_pedido(
        arm, tenant_id="ferreteria-prueba", resource_id="wa:+59170000001"
    )
    assert r_est.ok is False and r_est.unavailable is True

    r_comp = await tool_registrar_comprobante(
        arm,
        tenant_id="ferreteria-prueba",
        resource_id="wa:+59170000001",
        image_bytes=PNG_1X1,
        kapso_message_id="wamid.down.2",
    )
    assert r_comp.ok is False and r_comp.unavailable is True
    await client.aclose()


async def test_arm_client_sends_headers_and_parses_structured_4xx() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            409,
            json={"codigo": "stock_insuficiente", "error": "Sin stock suficiente"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    arm = ArmOrderSystem(
        base_url="http://arm.local",
        api_key="arm_live_secret_123",
        http_client=client,
    )

    with pytest.raises(ArmApiError) as exc_info:
        await arm.create_order(
            tenant_id="ferreteria-prueba",
            resource_id="wa:+59170000001",
            items=[("MART-01", 99)],
            delivery_type="recojo",
            kapso_message_id="wamid.99",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.codigo == "stock_insuficiente"
    assert seen_headers["authorization"] == "Bearer arm_live_secret_123"
    assert seen_headers["x-tenant-id"] == "ferreteria-prueba"
    assert seen_headers["idempotency-key"] == "wamid.99:crear_pedido"

    # tool_cotizar_carrito también devuelve error limpio sin inventar montos
    r_cot = await tool_cotizar_carrito(
        arm,
        tenant_id="ferreteria-prueba",
        items=[("MART-01", 99)],
        delivery_type="delivery",
    )
    assert r_cot.ok is False
    assert r_cot.error_code == "stock_insuficiente"
    await client.aclose()
