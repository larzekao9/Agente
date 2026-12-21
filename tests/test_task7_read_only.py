"""Tarea 7: En modo READ_ONLY se bloquean todas las escrituras y siguen las consultas."""

from typing import Any

import pytest

from nova.arm.schemas import (
    Hallazgo,
    Item5,
    Pedido,
    Producto,
    SalidaInformacionNegocio,
)
from nova.infra.models_gateway import ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class _StubRouterGateway:
    async def chat(self, *args: Any, **kwargs: Any) -> ChatResponse:
        return ChatResponse(
            content='{"route": "ventas", "reason": "stub"}',
            model="stub",
            provider="stub",
            used_fallback=False,
        )


class _SpyArm:
    def __init__(self) -> None:
        self.write_calls: list[str] = []

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferretería Solo Lectura",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. Central 123",
            ubicacionLink="",
            horarioTexto="Lunes a sábado 8:00 a 18:00",
            recojoDireccion="",
            recojoHorario="",
            metodosPago=[],
            qr=None,
        )

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 2) -> list[Hallazgo]:
        return [
            Hallazgo(
                id=1,
                fuenteId=1,
                titulo="Política de devoluciones",
                texto="Se aceptan devoluciones dentro de los 7 días con boleta.",
                puntaje=0.95,
            )
        ]

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Producto]:
        return [
            Producto(
                id="MART-01",
                nombre="Martillo carpintero",
                marca="Truper",
                descripcion="Martillo de acero",
                precio_bs=45.0,
                stock=10,
                categoria="Herramientas",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            )
        ]

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Pedido]:
        return [
            Pedido(
                codigo="PED-001",
                estado="pagado",
                situacion="En preparación",
                tipoEntrega="recojo",
                zona=None,
                entrega="en_preparacion",
                items=[
                    Item5(
                        productoId="MART-01",
                        nombre="Martillo",
                        cantidad=1,
                        precio_unitario_bs=10,
                        subtotal_bs=10,
                    )
                ],
                total_bs=45.0,
            )
        ]

    # Escrituras: ninguna debe llamarse en READ_ONLY
    async def create_order(self, **kwargs: Any) -> Any:
        self.write_calls.append("create_order")
        raise AssertionError("create_order no debe llamarse en READ_ONLY")

    async def cancel_order(self, **kwargs: Any) -> Any:
        self.write_calls.append("cancel_order")
        raise AssertionError("cancel_order no debe llamarse en READ_ONLY")

    async def request_return(self, **kwargs: Any) -> Any:
        self.write_calls.append("request_return")
        raise AssertionError("request_return no debe llamarse en READ_ONLY")

    async def register_delivery_data(self, **kwargs: Any) -> Any:
        self.write_calls.append("register_delivery_data")
        raise AssertionError("register_delivery_data no debe llamarse en READ_ONLY")

    async def choose_shipping_payment(self, **kwargs: Any) -> Any:
        self.write_calls.append("choose_shipping_payment")
        raise AssertionError("choose_shipping_payment no debe llamarse en READ_ONLY")

    async def register_receipt(self, **kwargs: Any) -> Any:
        self.write_calls.append("register_receipt")
        raise AssertionError("register_receipt no debe llamarse en READ_ONLY")

    async def request_human(self, **kwargs: Any) -> Any:
        self.write_calls.append("request_human")
        raise AssertionError("request_human no debe llamarse en READ_ONLY")


@pytest.mark.parametrize(
    ("text", "has_image"),
    [
        ("quiero 1 martillo", False),
        ("quiero cancelar mi pedido PED-001", False),
        ("quiero devolver mi pedido PED-001", False),
        ("mi dirección es Av. Central 123 mi cel es 71234567", False),
        ("lo pago directo al repartidor", False),
        ("", True),
    ],
)
async def test_read_only_blocks_all_writes(text: str, has_image: bool) -> None:
    arm = _SpyArm()
    graph = build_nova_graph(
        gateway=_StubRouterGateway(),  # type: ignore[arg-type]
        arm=arm,  # type: ignore[arg-type]
    )

    out = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id=f"ro-{hash((text, has_image))}",
        customer_id="cust-ro",
        user_input=text,
        has_image=has_image,
        media_storage_key="dummy/receipt.jpg" if has_image else None,
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )

    assert arm.write_calls == []
    assert out["model_used"] == "degraded:read_only"
    assert out["commerce_action"] == "read_only_blocked"
    assert "solo puedo responder consultas informativas" in out["reply_text"].lower()


async def test_read_only_allows_all_read_queries() -> None:
    arm = _SpyArm()
    graph = build_nova_graph(
        gateway=_StubRouterGateway(),  # type: ignore[arg-type]
        arm=arm,  # type: ignore[arg-type]
    )

    # 1. Saludo y datos del negocio
    r_hi = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="ro-reads-1",
        customer_id="cust-ro",
        user_input="hola",
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )
    assert "Ferretería Solo Lectura" in r_hi["reply_text"]

    r_hours = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="ro-reads-2",
        customer_id="cust-ro",
        user_input="¿cuál es el horario?",
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )
    assert "8:00 a 18:00" in r_hours["reply_text"]

    # 2. Política de devoluciones (consulta, no solicitud de devolución)
    r_pol = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="ro-reads-3",
        customer_id="cust-ro",
        user_input="¿cuál es su política de devoluciones?",
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )
    assert "7 días" in r_pol["reply_text"]

    # 3. Catálogo
    r_cat = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="ro-reads-4",
        customer_id="cust-ro",
        user_input="¿tienen martillo?",
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )
    assert "Martillo carpintero" in r_cat["reply_text"]

    # 4. Estado de pedido
    r_status = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id="ro-reads-5",
        customer_id="cust-ro",
        user_input="¿cómo va mi pedido PED-001?",
        degradation_mode="read_only",
        resource_id="wa:+59170000001",
    )
    assert "PED-001" in r_status["reply_text"]
    assert arm.write_calls == []
