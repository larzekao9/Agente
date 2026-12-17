"""Flujo comercial por código (Fase 2): conversación completa con un ARM simulado en memoria.

Comprueba que el grafo, sin tocar el modelo para pedidos, hace buscar → cotizar → crear pedido →
consultar estado, que nunca crea un pedido sin dos pasos explícitos del cliente, que las cifras
salen del ARM y que un ARM caído responde con el mensaje neutro.
"""

from types import SimpleNamespace
from typing import Any, Literal

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from nova.arm.client import ARM_UNAVAILABLE_FALLBACK_MESSAGE, ArmApiError, ArmUnavailableError
from nova.arm.schemas import (
    Item2,
    Item3,
    LineaCotizacion,
    Pedido,
    Producto,
    SalidaConfirmarCotizacion,
    SalidaCotizarCarrito,
    SalidaCotizarCarrito1,
    SalidaCotizarCarrito2,
    SalidaCrearPedido,
    SalidaEmitirCotizacion,
    TipoEntrega,
)
from nova.execution.commerce_flow import build_resource_id, normalize, product_tokens
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn

CATALOGO = [
    Producto(
        id="MART-01",
        nombre="Martillo Carpintero 16oz",
        categoria="Herramientas",
        marca="Truper",
        descripcion="",
        precio_bs=85.0,
        stock=10,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
    Producto(
        id="CLAV-01",
        nombre="Clavos 2 pulgadas 1kg",
        categoria="Ferretería",
        marca="Genérica",
        descripcion="",
        precio_bs=22.5,
        stock=40,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
    Producto(
        id="PINT-01",
        nombre="Pintura blanca 1 galón",
        categoria="Pinturas",
        marca="Colorín",
        descripcion="",
        precio_bs=180.0,
        stock=5,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
    Producto(
        id="PINT-02",
        nombre="Pintura azul 1 galón",
        categoria="Pinturas",
        marca="Colorín",
        descripcion="",
        precio_bs=185.0,
        stock=5,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
]


class FakeArm:
    """ARM en memoria: precios y totales los calcula ESTE objeto, como lo haría el ARM real."""

    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.down = False
        self.create_keys: list[str] = []
        self.human_requests: list[dict[str, Any]] = []
        self.policies: list[Any] = []
        self.cancelled: list[str] = []
        self.returns: list[dict[str, Any]] = []
        self.paid: set[str] = set()
        # ARM #5: cotizaciones persistidas, como en el ARM real.
        self.quotes: dict[tuple[str, int], dict[str, Any]] = {}
        self.current_quote: dict[str, tuple[str, int]] = {}
        self.price: dict[str, float] = {p.id: float(p.precio_bs) for p in CATALOGO}
        self.expired: set[tuple[str, int]] = set()
        self.replies: dict[str, Any] = {}
        self.quote_keys: list[str] = []
        self.legacy_orders = 0

    def _check(self) -> None:
        if self.down:
            raise ArmUnavailableError("caído")

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        self._check()
        actual = [p.model_copy(update={"precio_bs": self.price[p.id]}) for p in CATALOGO]
        if not query:
            return actual
        palabras = [normalize(w) for w in query.split()]
        return [
            p
            for p in actual
            if any(w in normalize(f"{p.nombre} {p.categoria} {p.marca}") for w in palabras)
        ]

    async def quote_cart(
        self,
        *,
        tenant_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
    ) -> SalidaCotizarCarrito:
        self._check()
        sub = sum(self.price[i] * q for i, q in items)
        if delivery_type == "delivery":
            return SalidaCotizarCarrito(
                SalidaCotizarCarrito2(
                    ok=True,
                    subtotal_bs=sub,
                    envio_bs=None,
                    total_bs=sub,
                    zona=None,
                    moneda="Bs",
                    envioPorCotizar=True,
                )
            )
        return SalidaCotizarCarrito(
            SalidaCotizarCarrito1(
                ok=True,
                subtotal_bs=sub,
                envio_bs=0,
                total_bs=sub,
                zona=None,
                moneda="Bs",
                envioPorCotizar=False,
            )
        )

    async def create_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
        kapso_message_id: str,
        step: str = "crear_pedido",
        direccion: str | None = None,
        reemplazar: list[str] | None = None,
    ) -> SalidaCrearPedido:
        self._check()
        self.create_keys.append(f"{kapso_message_id}:{step}")
        self.legacy_orders += 1
        lineas = []
        for pid, qty in items:
            prod = next(p for p in CATALOGO if p.id == pid)
            lineas.append(
                Item2(
                    productoId=pid,
                    nombre=prod.nombre,
                    cantidad=qty,
                    precio_unitario_bs=prod.precio_bs,
                    subtotal_bs=prod.precio_bs * qty,
                )
            )
        sub = sum(i.subtotal_bs for i in lineas)
        codigo = f"P-{len(self.orders) + 1:04d}"
        self.orders.append({"codigo": codigo, "resource_id": resource_id, "total": sub})
        return SalidaCrearPedido(
            codigo=codigo,
            tenantId=tenant_id,
            estado="pendiente_pago",
            tipoEntrega=TipoEntrega(delivery_type),
            zona=None,
            items=lineas,
            subtotal_bs=sub,
            envio_bs=0,
            total_bs=sub,
            creado="2026-12-10T00:00:00Z",
            envioPorCotizar=delivery_type == "delivery",
        )

    async def emit_quote(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
        kapso_message_id: str,
        step: str = "emitir_cotizacion",
    ) -> SalidaEmitirCotizacion:
        self._check()
        key = f"{kapso_message_id}:{step}"
        self.quote_keys.append(key)
        if key in self.replies:
            return self.replies[key]  # type: ignore[no-any-return]
        lineas = [
            LineaCotizacion(
                productoId=pid,
                nombre=next(p.nombre for p in CATALOGO if p.id == pid),
                cantidad=qty,
                precio_unitario_bs=self.price[pid],
                subtotal_bs=round(self.price[pid] * qty, 2),
            )
            for pid, qty in items
        ]
        sub = round(sum(ln.subtotal_bs for ln in lineas), 2)
        huella = (tuple(sorted(items)), delivery_type)
        prev = self.current_quote.get(resource_id)
        if prev is not None and self.quotes[prev]["huella"] == huella:
            qid, version = prev[0], prev[1] + 1
        else:
            qid, version = f"00000000-0000-4000-8000-{len(self.quotes) + 1:012d}", 1
        out = SalidaEmitirCotizacion(
            ok=True,
            quote_id=qid,
            version=version,
            estado="emitida",
            vigenteHasta="2026-12-10T02:00:00Z",
            moneda="Bs",
            tipoEntrega=TipoEntrega(delivery_type),
            lineas=lineas,
            subtotal_bs=sub,
            envio_bs=None if delivery_type == "delivery" else 0,
            envioPorCotizar=delivery_type == "delivery",
            total_bs=sub,
        )
        if prev is not None:
            self.quotes[prev]["estado"] = "reemplazada"
        self.quotes[(qid, version)] = {
            "out": out,
            "resource_id": resource_id,
            "huella": huella,
            "estado": "emitida",
        }
        self.current_quote[resource_id] = (qid, version)
        self.replies[key] = out
        return out

    async def confirm_quote(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        quote_id: str,
        version: int,
        kapso_message_id: str,
        step: str = "confirmar_cotizacion",
        direccion: str | None = None,
        reemplazar: list[str] | None = None,
    ) -> SalidaConfirmarCotizacion:
        self._check()
        key = f"{kapso_message_id}:{step}"
        self.create_keys.append(key)
        if key in self.replies:
            return self.replies[key]  # type: ignore[no-any-return]
        q = self.quotes.get((quote_id, version))
        if q is None or q["resource_id"] != resource_id:
            raise ArmApiError(status_code=404, codigo="cotizacion_invalida", message="no existe")
        if q["estado"] == "consumida":
            raise ArmApiError(
                status_code=409,
                codigo="cotizacion_no_vigente",
                message="ya usada",
                detalles={"pedidoCodigo": q["pedido"]},
            )
        if q["estado"] != "emitida":
            raise ArmApiError(
                status_code=409, codigo="cotizacion_no_vigente", message="reemplazada"
            )
        if (quote_id, version) in self.expired:
            raise ArmApiError(status_code=409, codigo="cotizacion_vencida", message="vencida")
        cot: SalidaEmitirCotizacion = q["out"]
        cambios = [
            {
                "productoId": ln.productoId,
                "motivo": "precio",
                "antes_bs": ln.precio_unitario_bs,
                "ahora_bs": self.price[ln.productoId],
            }
            for ln in cot.lineas
            if self.price[ln.productoId] != ln.precio_unitario_bs
        ]
        if cambios:
            raise ArmApiError(
                status_code=409,
                codigo="cotizacion_cambiada",
                message="cambió",
                detalles={"cambios": cambios},
            )
        codigo = f"P-{len(self.orders) + 1:04d}"
        self.orders.append({"codigo": codigo, "resource_id": resource_id, "total": cot.total_bs})
        q["estado"], q["pedido"] = "consumida", codigo
        out = SalidaConfirmarCotizacion(
            codigo=codigo,
            tenantId=tenant_id,
            estado="pendiente_pago",
            tipoEntrega=cot.tipoEntrega,
            zona=None,
            items=[
                Item2(
                    productoId=ln.productoId,
                    nombre=ln.nombre,
                    cantidad=ln.cantidad,
                    precio_unitario_bs=ln.precio_unitario_bs,
                    subtotal_bs=ln.subtotal_bs,
                )
                for ln in cot.lineas
            ],
            subtotal_bs=cot.subtotal_bs,
            envio_bs=0,
            total_bs=cot.total_bs,
            creado="2026-12-10T00:00:00Z",
            envioPorCotizar=cot.envioPorCotizar,
            quote_id=quote_id,
            version=version,
        )
        self.replies[key] = out
        return out

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Pedido]:
        self._check()
        return [
            Pedido(
                codigo=o["codigo"],
                estado="pagado" if o["codigo"] in self.paid else "pendiente",
                situacion="armado, esperando el pago",
                tipoEntrega="recojo",
                zona=None,
                entrega="por_preparar",
                items=[Item3(productoId="MART-01", nombre="Martillo Carpintero 16oz", cantidad=1)],
                total_bs=o["total"],
            )
            for o in self.orders
            if o["resource_id"] == resource_id and (order_code is None or o["codigo"] == order_code)
        ]

    async def request_human(self, **kwargs: Any) -> Any:
        self._check()
        self.human_requests.append(kwargs)
        return None

    async def search_policies(self, **kwargs: Any) -> list[Any]:
        self._check()
        return self.policies

    async def cancel_order(self, **kwargs: Any) -> Any:
        self._check()
        self.cancelled.append(kwargs["order_code"])
        return SimpleNamespace(
            codigo=kwargs["order_code"], stockRestaurado=True, pagoPendienteDeRevision=None
        )

    async def request_return(self, **kwargs: Any) -> Any:
        self._check()
        self.returns.append(kwargs)
        return SimpleNamespace(devolucionId=1, montoEstimadoBs=85.0)


class StubGateway:
    def __init__(self) -> None:
        self.calls = 0

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        self.calls += 1
        return ChatResponse(content="respuesta del modelo", model_used=model or "stub")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024


def test_helpers() -> None:
    assert build_resource_id(phone_number="+591 7000-0001") == "wa:+59170000001"
    assert build_resource_id(phone_number=None, business_scoped_user_id="abc") == "bsuid:abc"
    assert product_tokens(normalize("Quiero 2 martillos por favor")) == ["martillos"]


async def _turn(graph: Any, arm_msg: str, n: int, cid: str = "c1") -> dict[str, Any]:
    return await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id=cid,
        customer_id="u1",
        user_input=arm_msg,
        resource_id="wa:+59170000001",
        message_id=f"wamid.{cid}.{n}",
    )


async def test_conversation_buscar_cotizar_crear_consultar() -> None:
    arm, gw = FakeArm(), StubGateway()
    graph = build_nova_graph(gateway=gw, checkpointer=InMemorySaver(), arm=arm)

    r = await _turn(graph, "¿Cuánto cuesta el martillo?", 1)
    assert "85.00" in r["reply_text"] and r["model_used"] in {
        "code:commerce",
        "code:fallback",
        "qwen3:8b",
    }

    r = await _turn(graph, "Quiero 2 martillos", 2)
    assert "2 × Martillo" in r["reply_text"] and "recoges" in r["reply_text"]
    assert arm.orders == []  # todavía NO hay pedido

    r = await _turn(graph, "lo recojo en tienda", 3)
    assert "170.00" in r["reply_text"] and "Confirmas" in r["reply_text"]
    assert arm.orders == []  # falta la confirmación

    r = await _turn(graph, "sí, confirmo", 4)
    assert "P-0001" in r["reply_text"] and "170.00" in r["reply_text"]
    assert len(arm.orders) == 1 and arm.orders[0]["resource_id"] == "wa:+59170000001"
    # Claves derivadas del mensaje que confirma, no del modelo (ARM #5).
    assert arm.quote_keys == ["wamid.c1.4:emitir_cotizacion"]
    assert arm.create_keys == ["wamid.c1.4:confirmar_cotizacion"]
    assert arm.legacy_orders == 0  # el pedido nace de la cotización, no de crearPedido
    assert r["pending_cart"] is None

    r = await _turn(graph, "¿cómo va mi pedido P-0001?", 5)
    assert "P-0001" in r["reply_text"] and "esperando el pago" in r["reply_text"]
    assert gw.calls <= 15  # NLU + redacción IA (Tarea 8); el código controla los pedidos


async def test_ambiguous_product_asks_instead_of_guessing() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "quiero una pintura", 1, cid="c2")
    assert "Pintura blanca" in r["reply_text"] and "Pintura azul" in r["reply_text"]
    assert "¿Cuál prefieres" in r["reply_text"]
    assert r.get("pending_cart") and r["pending_cart"].get("disambiguation")
    assert r["pending_cart"].get("lineas") == [] and arm.orders == []


async def test_no_order_without_explicit_confirmation_and_cancel() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, "quiero clavos", 1, cid="c3")
    await _turn(graph, "delivery", 2, cid="c3")
    r = await _turn(graph, "bueno, déjame pensar", 3, cid="c3")
    # La charla la contesta el modelo; el carrito sigue ahí y no se crea nada.
    assert arm.orders == [] and r["pending_cart"]["lineas"]
    # Un «ok» suelto, sin que se haya preguntado, no confirma un pedido.
    r = await _turn(graph, "ok", 4, cid="c3")
    assert arm.orders == []
    r = await _turn(graph, "no, mejor no", 5, cid="c3")
    assert arm.orders == [] and r["pending_cart"] is None


async def test_delivery_quote_does_not_invent_shipping_cost() -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, "quiero 3 clavos", 1, cid="c4")
    r = await _turn(graph, "por delivery", 2, cid="c4")
    assert "67.50" in r["reply_text"] and "después de confirmar el pago" in r["reply_text"]


async def test_customer_only_sees_own_orders() -> None:
    arm = FakeArm()
    arm.orders.append({"codigo": "P-0099", "resource_id": "wa:+59179999999", "total": 10.0})
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "¿estado de mi pedido P-0099?", 1, cid="c5")
    assert "P-0099" not in r["reply_text"] or "No encontré" in r["reply_text"]


async def test_arm_down_gives_neutral_message() -> None:
    arm = FakeArm()
    arm.down = True
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    r = await _turn(graph, "quiero un martillo", 1, cid="c6")
    assert (
        r["reply_text"].startswith(ARM_UNAVAILABLE_FALLBACK_MESSAGE[:30])
        or "no puedo confirmar precios" in r["reply_text"].lower()
    )
    assert arm.orders == []


async def test_graph_without_arm_is_unchanged() -> None:
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver())
    r = await run_agent_turn(
        graph, tenant_id="t", conversation_id="x", customer_id="u", user_input="quiero un martillo"
    )
    assert r["model_used"] != "code:commerce"


@pytest.mark.parametrize(
    "texto", ["cancelar mi pedido", "quiero devolver el martillo", "tengo un reclamo"]
)
async def test_cancel_return_and_claims_never_create_orders(texto: str) -> None:
    arm = FakeArm()
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, texto, 1, cid="c7")
    assert arm.orders == []


async def test_generic_catalog_questions_list_products_instead_of_searching_a_word() -> None:
    for q in ("que productos tienen", "¿ese es todo el catálogo?", "muéstrame todos los productos"):
        arm = FakeArm()
        graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
        r = await _turn(graph, q, 1, cid="cat-gen")
        assert "Productos disponibles" in r["reply_text"], q
        assert "No encontré" not in r["reply_text"], q


async def test_catalog_list_says_when_it_is_truncated() -> None:
    from nova.execution.arm_tools import tool_buscar_catalogo

    arm = FakeArm()
    res = await tool_buscar_catalogo(arm, tenant_id="t1", query=None)
    total = len(CATALOGO)
    if total > 10:
        assert f"Te muestro 10 de {total}" in res.reply_text
    else:
        assert "Te muestro" not in res.reply_text
