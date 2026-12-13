"""Reglas de la memoria, sin base de datos: qué cambió, qué queda pendiente, qué se reemplaza."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Datos del tema que antes vivían solo en el estado del grafo.
TOPIC_FIELDS = (
    "pending_cart",
    "pending_action",
    "last_products",
    "seen_products",
    "saved_interest",
    "ancla",
    "alternatives",
    "topic_choices",
)


@dataclass(frozen=True)
class Decision:
    field: str  # producto | cantidad | entrega
    item_id: str
    old: dict[str, Any] | None
    new: dict[str, Any] | None
    # Estado con el que quedan las anteriores del mismo campo y producto.
    closes: str = "reemplazada"
    closes_item: str = ""


def _lines(cart: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return {str(ln["id"]): ln for ln in (cart or {}).get("lineas") or []}


def _value(line: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(line["id"]), "nombre": line["nombre"], "cantidad": int(line["cantidad"])}


def cart_decisions(
    before: dict[str, Any] | None, after: dict[str, Any] | None, *, order_created: bool = False
) -> list[Decision]:
    """Lo que cambió en el carrito. Un pedido creado no anula nada: lo confirma."""
    if order_created:
        return []
    old, new = _lines(before), _lines(after)
    removed = [old[i] for i in old if i not in new]
    added = [new[i] for i in new if i not in old]
    out: list[Decision] = []
    if len(removed) == 1 and len(added) == 1:
        gone, came = removed[0], added[0]
        out.append(
            Decision(
                "producto",
                str(came["id"]),
                _value(gone),
                _value(came),
                closes_item=str(gone["id"]),
            )
        )
    else:
        out += [
            Decision("producto", str(ln["id"]), _value(ln), None, "anulada", str(ln["id"]))
            for ln in removed
        ]
        out += [Decision("producto", str(ln["id"]), None, _value(ln)) for ln in added]
    for item_id in old.keys() & new.keys():
        was, now = int(old[item_id]["cantidad"]), int(new[item_id]["cantidad"])
        if was != now:
            out.append(
                Decision("cantidad", item_id, {"cantidad": was}, {"cantidad": now}, "reemplazada")
            )
    was_mode, now_mode = (before or {}).get("entrega"), (after or {}).get("entrega")
    if now_mode and was_mode != now_mode:
        out.append(
            Decision("entrega", "", {"modo": was_mode} if was_mode else None, {"modo": now_mode})
        )
    return out


def open_question(
    cart: dict[str, Any] | None, pending_action: dict[str, Any] | None
) -> tuple[str, list[dict[str, Any]]] | None:
    """Qué está esperando el agente que el cliente conteste."""
    if disamb := (cart or {}).get("disambiguation"):
        return "elegir_opcion", list(disamb.get("opciones") or [])
    if pending_action:
        return "accion", [dict(pending_action)]
    if (cart or {}).get("lineas"):
        return ("confirmar" if (cart or {}).get("entrega") else "entrega"), []
    return None


def track_alternatives(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    alternatives: dict[str, list[dict[str, Any]]] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Recuerda entre qué opciones eligió cada producto del carrito, para poder volver atrás."""
    lines = _lines(after)
    known = {k: v for k, v in (alternatives or {}).items() if k in lines}
    old = _lines(before)
    offered = list(((before or {}).get("disambiguation") or {}).get("opciones") or [])
    for item_id in lines:
        if item_id in old:
            continue
        if any(str(o["id"]) == item_id for o in offered):
            known[item_id] = offered
            continue
        # Reemplazo: el nuevo hereda las opciones del que salió.
        for options in (alternatives or {}).values():
            if any(str(o["id"]) == item_id for o in options):
                known[item_id] = options
    return known
