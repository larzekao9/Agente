"""El catálogo para el cerebro con herramientas, pensado para crecer de 20 a miles de productos.

- Mapa: Claude siempre sabe qué existe. Con pocos productos ve todos los nombres; con muchos,
  las categorías y cuántos hay en cada una, y entra a una categoría con `ver_categoria`.
- Búsqueda: por palabras (la del sistema del negocio) y por sentido (vectores de cada producto,
  calculados en segundo plano y guardados en memoria hasta que el catálogo cambie).
"""

import asyncio
import hashlib
import math
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import structlog

from nova.arm.client import OrderSystem
from nova.arm.schemas import Producto

logger = structlog.get_logger(__name__)

# Hasta aquí el mapa trae todos los nombres (unos 6.000 caracteres); más, solo categorías.
NOMBRES_EN_MAPA = 150
POR_CATEGORIA = 80
MIN_PARECIDO = 0.5
VIGENCIA_SEGUNDOS = 600


@dataclass
class _Indice:
    firma: str
    ids: list[str]
    vectores: list[list[float]]
    hecho: float


_indices: dict[str, _Indice] = {}
_armando: set[str] = set()


def firma(productos: list[Producto]) -> str:
    """Cambia si cambia algún producto, para rehacer los vectores solo cuando hace falta."""
    texto = "|".join(f"{p.id}:{p.nombre}:{p.descripcion}:{p.categoria}" for p in productos)
    return hashlib.sha256(texto.encode()).hexdigest()[:16]


def _texto(p: Producto) -> str:
    extra = " ".join(f"{k}: {v}" for k, v in (p.atributos or {}).items())
    return f"{p.nombre}. {p.categoria}. {p.marca}. {p.descripcion} {extra}".strip()[:600]


def _coseno(a: list[float], b: list[float]) -> float:
    num = sum(x * y for x, y in zip(a, b, strict=False))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


def por_categoria(productos: list[Producto]) -> dict[str, list[Producto]]:
    grupos: dict[str, list[Producto]] = defaultdict(list)
    for p in productos:
        grupos[(p.categoria or "otros").strip().lower()].append(p)
    return dict(sorted(grupos.items()))


def mapa(productos: list[Producto]) -> str:
    """Lo que existe en la tienda, en el tamaño que quepa."""
    grupos = por_categoria(productos)
    if len(productos) <= NOMBRES_EN_MAPA:
        filas = [
            f"- {cat}: " + "; ".join(f"{p.nombre} [{p.id}]" for p in lista)
            for cat, lista in grupos.items()
        ]
        return (
            f"CATÁLOGO COMPLETO ({len(productos)} productos; precios y stock con herramientas):\n"
            + "\n".join(filas)
        )
    filas = [f"- {cat}: {len(lista)} productos" for cat, lista in grupos.items()]
    return (
        f"CATÁLOGO ({len(productos)} productos, por categoría). Para ver los de una categoría usa "
        "`ver_categoria`; para algo concreto, `buscar_productos`:\n" + "\n".join(filas)
    )


async def _armar_indice(gateway: Any, tenant_id: str, productos: list[Producto]) -> None:
    """Calcula los vectores de todos los productos sin frenar la conversación."""
    try:
        vectores: list[list[float]] = []
        for p in productos:
            vectores.append(await gateway.embed(_texto(p)))
        _indices[tenant_id] = _Indice(
            firma(productos), [p.id for p in productos], vectores, time.monotonic()
        )
        logger.info("catalogo_vectores_listos", tenant=tenant_id, productos=len(productos))
    except Exception as exc:  # sin vectores se busca solo por palabras
        logger.warning("catalogo_vectores_fallo", error=str(exc)[:200])
    finally:
        _armando.discard(tenant_id)


def _preparar(gateway: Any, tenant_id: str, productos: list[Producto]) -> _Indice | None:
    """El índice si está al día; si no, lo pide en segundo plano y por ahora no hay."""
    indice = _indices.get(tenant_id)
    al_dia = indice is not None and indice.firma == firma(productos)
    viejo = indice is None or time.monotonic() - indice.hecho > VIGENCIA_SEGUNDOS
    if (not al_dia or viejo) and (
        tenant_id not in _armando and gateway is not None and hasattr(gateway, "embed")
    ):
        _armando.add(tenant_id)
        asyncio.get_running_loop().create_task(_armar_indice(gateway, tenant_id, productos))
    return indice if al_dia else None


async def buscar(
    arm: OrderSystem, gateway: Any, tenant_id: str, consulta: str, *, k: int = 12
) -> list[Producto]:
    """Primero lo que coincide por palabras; después lo que se parece por sentido."""
    todos = await arm.search_catalog(tenant_id=tenant_id, query=None)
    por_palabras = await arm.search_catalog(tenant_id=tenant_id, query=consulta)
    encontrados = list(por_palabras[:k])
    indice = _preparar(gateway, tenant_id, todos)
    if indice is None or len(encontrados) >= k:
        return encontrados
    try:
        pregunta = await gateway.embed(consulta[:300])
    except Exception:  # sin vectores para la consulta, quedan las palabras
        return encontrados
    puntaje = sorted(
        ((_coseno(pregunta, v), pid) for pid, v in zip(indice.ids, indice.vectores, strict=False)),
        reverse=True,
    )
    vistos = {p.id for p in encontrados}
    por_id = {p.id: p for p in todos}
    for parecido, pid in puntaje:
        if len(encontrados) >= k or parecido < MIN_PARECIDO:
            break
        if pid not in vistos and pid in por_id:
            encontrados.append(por_id[pid])
            vistos.add(pid)
    return encontrados
