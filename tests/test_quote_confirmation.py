"""ARM #5: el pedido nace solo de una cotización persistida que el cliente aceptó.

Usa el ARM simulado de `test_commerce_flow` (cotizaciones con versión, consumo y réplica por
clave) y un transporte HTTP falso para el cliente real.
"""

import json
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from nova.arm.client import ArmApiError, ArmOrderSystem
from nova.execution.commerce_flow import confirm_cart, handle_commerce_turn
from nova.orchestration.graph import build_nova_graph
from tests.test_commerce_flow import FakeArm, StubGateway, _turn

RES = "wa:+59170000001"
QID = "00000000-0000-4000-8000-000000000001"


async def _cart_ready(arm: FakeArm, cid: str) -> Any:
    graph = build_nova_graph(gateway=StubGateway(), checkpointer=InMemorySaver(), arm=arm)
    await _turn(graph, "Quiero 2 martillos", 1, cid=cid)
    r = await _turn(graph, "lo recojo en tienda", 2, cid=cid)
    assert "170.00" in r["reply_text"] and arm.orders == []
    return graph


async def test_price_change_after_showing_asks_again_and_never_charges_silently() -> None:
    arm = FakeArm()
    graph = await _cart_ready(arm, "q1")
    arm.price["MART-01"] = 95.0  # el dueño subió el precio mientras el cliente decidía

    r = await _turn(graph, "sí, confirmo", 3, cid="q1")
    assert arm.orders == []
    assert "190.00" in r["reply_text"] and "Confirmas" in r["reply_text"]
    assert arm.create_keys == []  # ni siquiera se intentó confirmar lo que no vio
    assert r["pending_cart"]["cotizacion"]["total_bs"] == 190.0

    r = await _turn(graph, "sí", 4, cid="q1")
    assert len(arm.orders) == 1 and arm.orders[0]["total"] == 190.0
    assert "190.00" in r["reply_text"]
    # La aceptación nueva confirma ESA cotización: no se emite otra.
    assert arm.quote_keys == ["wamid.q1.3:emitir_cotizacion"]
    assert arm.create_keys == ["wamid.q1.4:confirmar_cotizacion"]


async def test_price_change_between_reacceptance_and_confirm_is_rejected_by_arm() -> None:
    arm = FakeArm()
    graph = await _cart_ready(arm, "q2")
    arm.price["MART-01"] = 95.0
    await _turn(graph, "sí, confirmo", 3, cid="q2")
    arm.price["MART-01"] = 99.0  # cambia otra vez antes del segundo «sí»

    r = await _turn(graph, "sí", 4, cid="q2")
    assert arm.orders == []
    assert "95.00" in r["reply_text"] and "99.00" in r["reply_text"]
    assert "198.00" in r["reply_text"] and "Confirmas" in r["reply_text"]
    assert arm.quote_keys[-1] == "wamid.q2.4:reemitir_cotizacion"


async def test_expired_quote_is_reissued_and_needs_new_acceptance() -> None:
    arm = FakeArm()
    graph = await _cart_ready(arm, "q3")
    arm.price["MART-01"] = 95.0
    r = await _turn(graph, "sí, confirmo", 3, cid="q3")
    stored = r["pending_cart"]["cotizacion"]
    arm.expired.add((stored["quote_id"], stored["version"]))
    arm.price["MART-01"] = 85.0

    r = await _turn(graph, "sí", 4, cid="q3")
    assert arm.orders == []
    assert "venció" in r["reply_text"] and "170.00" in r["reply_text"]


@pytest.mark.parametrize(
    "texto",
    [
        "sí, pero más barato",
        "ok pero con descuento",
        "si me lo dejas en 150",
        "dale siempre que llegue hoy",
    ],
)
async def test_conditional_yes_is_not_acceptance(texto: str) -> None:
    arm = FakeArm()
    graph = await _cart_ready(arm, f"cond-{abs(hash(texto))}")
    r = await _turn(graph, texto, 3, cid=f"cond-{abs(hash(texto))}")
    assert arm.orders == [] and arm.quote_keys == [] and arm.create_keys == []
    assert r["pending_cart"] and r["pending_cart"]["lineas"]


def _ready_cart() -> dict[str, Any]:
    return {
        "lineas": [
            {
                "id": "MART-01",
                "nombre": "Martillo Carpintero 16oz",
                "cantidad": 2,
                "precio_bs": 85.0,
            }
        ],
        "entrega": "recojo",
        "total_mostrado": 170.0,
    }


async def test_same_confirmation_message_creates_one_order() -> None:
    arm = FakeArm()
    kwargs: dict[str, Any] = {
        "tenant_id": "t",
        "resource_id": RES,
        "message_id": "wamid.dup",
        "cart": _ready_cart(),
    }
    first = await confirm_cart(arm, **kwargs)
    second = await confirm_cart(arm, **kwargs)
    assert first.action == second.action == "order_created"
    assert len(arm.orders) == 1
    assert first.authorized_order_codes == second.authorized_order_codes == {"P-0001"}


async def test_consumed_quote_reports_existing_order_instead_of_a_new_one() -> None:
    arm = FakeArm()
    done = await confirm_cart(
        arm, tenant_id="t", resource_id=RES, message_id="wamid.a", cart=_ready_cart()
    )
    assert done.action == "order_created"
    stale = {**_ready_cart(), "cotizacion": arm.quotes[(QID, 1)]["out"].model_dump(mode="json")}
    again = await confirm_cart(
        arm, tenant_id="t", resource_id=RES, message_id="wamid.b", cart=stale
    )
    assert again.action == "order_already_created" and "P-0001" in again.reply_text
    assert len(arm.orders) == 1


async def test_stored_quote_that_does_not_match_the_cart_is_never_confirmed() -> None:
    arm = FakeArm()
    old = await arm.emit_quote(
        tenant_id="t",
        resource_id=RES,
        items=[("MART-01", 5)],
        delivery_type="recojo",
        kapso_message_id="wamid.old",
    )
    cart = {**_ready_cart(), "cotizacion": old.model_dump(mode="json")}
    out = await confirm_cart(arm, tenant_id="t", resource_id=RES, message_id="wamid.c", cart=cart)
    assert out.action == "order_created" and arm.orders[0]["total"] == 170.0


async def test_old_arm_without_quotes_keeps_the_legacy_order() -> None:
    class OldArm(FakeArm):
        async def emit_quote(self, **kwargs: Any) -> Any:
            raise ArmApiError(status_code=404, codigo="operacion_no_encontrada", message="no")

    arm = OldArm()
    out = await confirm_cart(
        arm, tenant_id="t", resource_id=RES, message_id="wamid.l", cart=_ready_cart()
    )
    assert out.action == "order_created" and arm.legacy_orders == 1


async def test_read_only_mode_never_emits_or_confirms() -> None:
    arm = FakeArm()
    out = await handle_commerce_turn(
        arm,
        tenant_id="t",
        resource_id=RES,
        message_id="wamid.ro",
        text="sí, confirmo",
        pending_cart=_ready_cart(),
        read_only=True,
    )
    assert out.action == "read_only_blocked"
    assert arm.quote_keys == [] and arm.create_keys == [] and arm.orders == []


async def test_http_client_sends_quote_operations_with_derived_keys() -> None:
    seen: list[tuple[str, dict[str, Any], str | None]] = []
    linea = {
        "productoId": "MART-01",
        "nombre": "Martillo",
        "cantidad": 2,
        "precio_unitario_bs": 85.0,
        "subtotal_bs": 170.0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        seen.append((op, body, request.headers.get("Idempotency-Key")))
        if op == "emitirCotizacion":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "quote_id": QID,
                    "version": 1,
                    "estado": "emitida",
                    "vigenteHasta": "2026-12-10T02:00:00Z",
                    "moneda": "Bs",
                    "tipoEntrega": "recojo",
                    "lineas": [linea],
                    "subtotal_bs": 170.0,
                    "envio_bs": 0,
                    "envioPorCotizar": False,
                    "total_bs": 170.0,
                },
            )
        return httpx.Response(
            409,
            json={
                "error": "La cotización cambió",
                "codigo": "cotizacion_cambiada",
                "detalles": {"cambios": [{"productoId": "MART-01", "motivo": "precio"}]},
            },
        )

    arm = ArmOrderSystem(
        base_url="http://arm.local",
        api_key="arm_live_test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    cot = await arm.emit_quote(
        tenant_id="t",
        resource_id=RES,
        items=[("MART-01", 2)],
        delivery_type="recojo",
        kapso_message_id="wamid.h",
    )
    assert cot.quote_id == QID and cot.total_bs == 170.0
    with pytest.raises(ArmApiError) as exc:
        await arm.confirm_quote(
            tenant_id="t",
            resource_id=RES,
            quote_id=QID,
            version=1,
            kapso_message_id="wamid.h",
        )
    assert exc.value.codigo == "cotizacion_cambiada"
    assert exc.value.detalles["cambios"][0]["motivo"] == "precio"
    assert seen[0] == (
        "emitirCotizacion",
        {
            "resourceId": RES,
            "items": [{"productoId": "MART-01", "cantidad": 2}],
            "tipoEntrega": "recojo",
            "deliveryExterno": False,
        },
        "wamid.h:emitir_cotizacion",
    )
    assert seen[1] == (
        "confirmarCotizacion",
        {"resourceId": RES, "quote_id": QID, "version": 1},
        "wamid.h:confirmar_cotizacion",
    )
