"""Adaptador ARM → hechos comerciales neutros de Nova (Agente #11, ADR-001)."""

from __future__ import annotations

from typing import Any

from nova.arm.schemas import Producto
from nova.commerce.facts import ProductFact, now

SOURCE = "arm:v1/buscarProductos"


def product_fact(
    p: Producto | dict[str, Any], *, tenant_id: str, source: str = SOURCE
) -> ProductFact:
    """Un producto del ARM como hecho con procedencia. Acepta el modelo o su versión JSON."""
    data = p.model_dump(mode="json") if isinstance(p, Producto) else dict(p)
    return ProductFact(
        product_id=str(data["id"]),
        nombre=str(data.get("nombre") or ""),
        precio=str(data.get("precio_bs") or 0),
        stock=float(data.get("stock") or 0),
        tenant_id=tenant_id,
        source=str(data.get("_source") or source),
        fetched_at=str(data.get("_fetched_at") or now().isoformat()),
        descripcion=str(data.get("descripcion") or ""),
        categoria=str(data.get("categoria") or ""),
        atributos={str(k): str(v) for k, v in (data.get("atributos") or {}).items()},
        mayoreo_desde=float(data.get("precio_mayoreo_desde_unidades") or 0),
    )
