"""Fotos del cliente: separar un comprobante de la foto de una pieza y unir las respuestas."""

from __future__ import annotations

import re

from nova.arm.client import OrderSystem
from nova.execution.commerce_flow import (
    normalize,
    only_points,
    product_tokens,
    search_catalog_outcome,
)
from nova.execution.nlu_nlg import TurnFacts

# Si el texto habla de pago, la foto es el comprobante: no se le pregunta al modelo.
PAYMENT_WORDS_RE = re.compile(r"\b(comprobante|pago|pague|transfer\w*|deposit\w*|qr|recibo)\b")


def adds_nothing(query: str, objeto: str) -> bool:
    """«¿tienes esto?» o «el candado» junto a la foto de un candado: ya lo contesta la foto."""
    words = {w.rstrip("s") for w in product_tokens(normalize(query))}
    seen = {w.rstrip("s") for w in normalize(objeto).split()}
    return not words or only_points(query) or words <= seen


async def photo_facts(
    arm: OrderSystem, *, tenant_id: str, objeto: str, pending_cart: dict[str, object] | None
) -> TurnFacts:
    out = await search_catalog_outcome(
        arm, tenant_id=tenant_id, query=objeto, pending_cart=pending_cart
    )
    products = out.products[:3]
    if products:
        lines = "\n".join(f"- {p['nombre']}: Bs {float(p['precio_bs']):.2f}" for p in products)
        reply = (
            f"Por la foto parece: {objeto}. Lo más parecido que tengo:\n{lines}\n"
            "¿Es alguno de estos? Si no, dime la medida o para qué es. "
            "Si era un comprobante de pago, escribe «comprobante» y envíalo de nuevo."
        )
    else:
        reply = (
            f"Por la foto parece: {objeto}, pero no encuentro nada así. ¿Me dices cómo se llama "
            "o la medida? Si era un comprobante de pago, escribe «comprobante» y envíalo de nuevo."
        )
    return TurnFacts(
        items=[{"tema": "foto", "objeto": objeto}],
        fallback_parts=[reply],
        pending_cart=pending_cart,
        authorized_amounts_bs=set(out.authorized_amounts_bs),
        last_products=list(products),
        action="photo_search",
        verbatim=True,
    )


def absorb_facts(base: TurnFacts | None, extra: TurnFacts) -> TurnFacts:
    """Suma lo que encontró un especialista de consulta sin tocar el carrito ni la acción."""
    if base is None:
        return extra
    base.items += extra.items
    base.exact_blocks += extra.exact_blocks
    base.fallback_parts += extra.fallback_parts
    base.authorized_amounts_bs |= extra.authorized_amounts_bs
    base.authorized_order_codes |= extra.authorized_order_codes
    base.preserve_pii_tokens |= extra.preserve_pii_tokens
    base.required_tokens |= extra.required_tokens
    base.required_any_groups += extra.required_any_groups
    base.last_products = extra.last_products or base.last_products
    base.business_name = base.business_name or extra.business_name
    base.escalate_summary = base.escalate_summary or extra.escalate_summary
    base.outbound_image = base.outbound_image or extra.outbound_image
    base.listing = base.listing or extra.listing
    base.focused_product_id = extra.focused_product_id or base.focused_product_id
    base.action = base.action or extra.action
    base.verbatim = base.verbatim or extra.verbatim
    base.ledger.merge(extra.ledger)
    return base


def merge_facts(previous: TurnFacts | None, new: TurnFacts) -> TurnFacts:
    """Lo que ya contestó un especialista no se pierde cuando trabaja el siguiente."""
    if previous is None:
        return new
    new.items = [*previous.items, *new.items]
    new.exact_blocks = [*previous.exact_blocks, *new.exact_blocks]
    new.fallback_parts = [*previous.fallback_parts, *new.fallback_parts]
    new.authorized_amounts_bs |= previous.authorized_amounts_bs
    new.authorized_order_codes |= previous.authorized_order_codes
    new.required_tokens |= previous.required_tokens
    new.required_any_groups = [*previous.required_any_groups, *new.required_any_groups]
    new.last_products = new.last_products or previous.last_products
    new.escalate_summary = new.escalate_summary or previous.escalate_summary
    new.verbatim = new.verbatim or previous.verbatim
    new.ledger.merge(previous.ledger)
    return new
