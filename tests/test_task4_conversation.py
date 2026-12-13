"""Pruebas de Tarea 4: desambiguación, múltiples productos, entrega en medio y 'sí' sin contexto."""

from __future__ import annotations

from typing import Any

from nova.arm.schemas import Producto, SalidaCotizarCarrito, SalidaCotizarCarrito1
from nova.execution.attention_flow import FALLBACK_UNRECOGNIZED_REPLY
from nova.execution.commerce_flow import handle_commerce_turn
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class DummyGateway:
    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        return ChatResponse(content='{"route":"ventas"}', model_used="dummy")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class FakeCatalogArm:
    def __init__(self) -> None:
        self._productos = [
            Producto(
                id="TAL-650",
                nombre="Taladro Percutor 650W",
                categoria="Herramientas",
                marca="Truper",
                descripcion="650W",
                precio_bs=320.0,
                stock=10,
                precio_mayoreo_desde_unidades=5,
                atributos={},
            ),
            Producto(
                id="TAL-900",
                nombre="Taladro Percutor 900W",
                categoria="Herramientas",
                marca="Truper",
                descripcion="900W",
                precio_bs=450.0,
                stock=5,
                precio_mayoreo_desde_unidades=5,
                atributos={},
            ),
            Producto(
                id="MAR-01",
                nombre="Martillo Carpintero 16oz",
                categoria="Herramientas",
                marca="Truper",
                descripcion="Mango madera",
                precio_bs=85.0,
                stock=20,
                precio_mayoreo_desde_unidades=10,
                atributos={},
            ),
            Producto(
                id="BIS-BLA",
                nombre="Bisagra blanca 3 pulgadas",
                categoria="Ferreteria",
                marca="Stanley",
                descripcion="Color blanco",
                precio_bs=12.0,
                stock=50,
                precio_mayoreo_desde_unidades=20,
                atributos={},
            ),
            Producto(
                id="BIS-NEG",
                nombre="Bisagra negra 3 pulgadas",
                categoria="Ferreteria",
                marca="Stanley",
                descripcion="Color negro",
                precio_bs=14.0,
                stock=50,
                precio_mayoreo_desde_unidades=20,
                atributos={},
            ),
        ]

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        if not query:
            return self._productos
        q = query.lower()
        return [
            p
            for p in self._productos
            if any(tok in f"{p.nombre} {p.id} {p.descripcion}".lower() for tok in q.split())
        ]

    async def quote_cart(
        self, *, tenant_id: str, items: list[tuple[str, int]], delivery_type: str
    ) -> SalidaCotizarCarrito:
        by_id = {p.id: p for p in self._productos}
        sub = sum(by_id[pid].precio_bs * qty for pid, qty in items)
        return SalidaCotizarCarrito(
            root=SalidaCotizarCarrito1(
                ok=True,
                subtotal_bs=sub,
                envio_bs=0.0,
                total_bs=sub,
                zona=None,
                moneda="Bs",
                envioPorCotizar=False,
            )
        )

    async def search_policies(self, **kwargs: Any) -> list[Any]:
        return []

    async def get_customer_order(self, **kwargs: Any) -> list[Any]:
        return []


async def test_task4_multi_product_disambiguation_preserves_clear_items() -> None:
    """'un martillo y dos bisagras' -> elegir 'la blanca' -> martillo ×1 y bisagra ×2."""
    arm = FakeCatalogArm()
    common = {
        "tenant_id": "ferreteria",
        "resource_id": "wa:+59170000001",
        "message_id": "m1",
    }

    # Paso 1: un martillo (claro) y dos bisagras (ambiguo)
    out1 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="un martillo y dos bisagras",
        pending_cart=None,
        **common,
    )
    assert out1.handled is True
    assert out1.action == "ambiguous"
    assert out1.pending_cart is not None
    assert len(out1.pending_cart["lineas"]) == 1
    assert out1.pending_cart["lineas"][0]["id"] == "MAR-01"
    assert out1.pending_cart["disambiguation"]["cantidad"] == 2

    # Paso 2: si dice "recojo" en medio de la desambiguación, lo anota sin perder las opciones
    out_mid = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="recojo",
        pending_cart=out1.pending_cart,
        **common,
    )
    assert out_mid.handled is True
    assert out_mid.action == "ambiguous"
    assert out_mid.pending_cart is not None
    assert out_mid.pending_cart["entrega"] == "recojo"

    # Paso 3: elige por nombre parcial ("dame la blanca") -> cotiza con martillo ×1 y bisagra ×2
    out2 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="dame la blanca",
        pending_cart=out_mid.pending_cart,
        **common,
    )
    assert out2.handled is True
    assert out2.action == "quoted"
    assert "1 × Martillo Carpintero 16oz" in out2.reply_text
    assert "2 × Bisagra blanca 3 pulgadas" in out2.reply_text
    assert "Bs 109.00" in out2.reply_text


async def test_task4_choose_by_watts_number_and_code_and_bare_si() -> None:
    arm = FakeCatalogArm()
    common = {
        "tenant_id": "ferreteria",
        "resource_id": "wa:+59170000001",
        "message_id": "m2",
    }

    # Elección por nombre parcial ("el de 650W")
    o1 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="quiero un taladro",
        pending_cart=None,
        **common,
    )
    assert o1.action == "ambiguous"
    o2 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="el de 650W",
        pending_cart=o1.pending_cart,
        **common,
    )
    assert o2.action == "cart_started"
    assert "Taladro Percutor 650W" in o2.reply_text

    # Elección por ordinal ("el segundo")
    o3 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="el segundo",
        pending_cart=o1.pending_cart,
        **common,
    )
    assert o3.action == "cart_started"
    assert "Taladro Percutor 900W" in o3.reply_text

    # Elección por código ("TAL-650")
    o4 = await handle_commerce_turn(
        arm,  # type: ignore[arg-type]
        text="TAL-650",
        pending_cart=o1.pending_cart,
        **common,
    )
    assert o4.action == "cart_started"
    assert "Taladro Percutor 650W" in o4.reply_text

    # "sí" sin nada pendiente -> respuesta fija, nunca RAG
    graph = build_nova_graph(gateway=DummyGateway(), arm=arm)  # type: ignore[arg-type]
    res_si = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_bare_si",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="sí",
    )
    assert res_si["reply_text"] == FALLBACK_UNRECOGNIZED_REPLY
    assert res_si["model_used"] == "code:fallback"
