"""Lo que se le contesta al pausar o retomar, con precios verificados en el ARM."""

from __future__ import annotations

from typing import Any

from nova.arm.client import OrderSystem
from nova.execution.arm_tools import tool_buscar_catalogo
from nova.execution.commerce_flow import CommerceOutcome, cart_view


async def topic_outcome(
    arm: OrderSystem, *, tenant_id: str, notice: dict[str, Any], cart: dict[str, Any] | None
) -> CommerceOutcome:
    kind = notice.get("kind")
    if kind == "paused":
        label = str(notice.get("label") or "lo que estabas viendo")
        return CommerceOutcome(
            handled=True,
            reply_text=(
                f"Dejé en pausa tu pedido de {label}. "
                "Cuando quieras retomarlo, dime «volvamos a» y el producto."
            ),
            pending_cart=cart,
            action="topic_paused",
        )
    if kind == "choose":
        listed = "\n".join(
            f"{i}. {option['label']}" for i, option in enumerate(notice["options"], start=1)
        )
        return CommerceOutcome(
            handled=True,
            reply_text=f"Tienes más de un pedido en pausa:\n{listed}\n¿Cuál retomo?",
            pending_cart=cart,
            action="topic_choose",
        )
    out = cart_view(await _with_todays_prices(arm, tenant_id, cart))
    out.reply_text = f"Retomamos.\n{out.reply_text}"
    return out


async def _with_todays_prices(
    arm: OrderSystem, tenant_id: str, cart: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Pudo pasar tiempo: el precio que se muestra es el del ARM, no el guardado."""
    if not (cart or {}).get("lineas"):
        return cart
    assert cart is not None
    lines = [dict(line) for line in cart["lineas"]]
    for line in lines:
        res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=str(line["nombre"]))
        if not res.ok:
            break
        for product in res.data.get("productos", []):
            if str(product["id"]) == str(line["id"]):
                line["precio_bs"] = float(product["precio_bs"])
    return {**cart, "lineas": lines}
