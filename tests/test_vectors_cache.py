"""Fragmentos vectoriales y caché de consultas al ARM."""

from typing import Any

from nova.arm import cache
from nova.arm.client import ArmOrderSystem
from nova.arm.schemas import Producto
from nova.config import get_settings
from nova.context.vectors import CHUNK_CHARS, fragments


def test_long_messages_are_split_between_sentences() -> None:
    text = " ".join(f"Esta es la frase número {i} del relato." for i in range(40))
    pieces = fragments(text)
    assert len(pieces) > 1 and all(len(p) <= CHUNK_CHARS for p in pieces)
    assert fragments("sí") == [] and fragments("hola") == []


class _Memory(cache.CachedArmOrderSystem):
    """La caché con un diccionario en lugar de la base."""

    def __init__(self) -> None:
        super().__init__(settings=get_settings(), api_key="clave-de-prueba")
        self.saved: dict[tuple[str, str, str], Any] = {}

    async def _read(self, tenant_id: str, operation: str, key: str) -> Any:
        return self.saved.get((tenant_id, operation, key))

    async def _store(
        self, tenant_id: str, operation: str, key: str, question: str, payload: Any, ttl: float
    ) -> None:
        self.saved[(tenant_id, operation, key)] = payload


async def test_the_same_search_reaches_the_arm_only_once(monkeypatch: Any) -> None:
    asked: list[str | None] = []

    async def _search(self: Any, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        asked.append(query)
        return [
            Producto(
                id="1",
                nombre="Candado",
                categoria="Cerrajería",
                marca="Genérica",
                descripcion="",
                precio_bs=75,
                stock=4,
                precio_mayoreo_desde_unidades=0,
                atributos={},
            )
        ]

    monkeypatch.setattr(ArmOrderSystem, "search_catalog", _search)
    arm = _Memory()
    first = await arm.search_catalog(tenant_id="a", query="Candado")
    again = await arm.search_catalog(tenant_id="a", query="candado")
    assert first == again and asked == ["Candado"]
    # Cada negocio tiene lo suyo.
    await arm.search_catalog(tenant_id="b", query="candado")
    assert len(asked) == 2


def test_punctuation_does_not_change_the_cache_key() -> None:
    assert cache.cache_key("¿Aceptan devoluciones ?") == cache.cache_key("aceptan devoluciones")
    assert cache.cache_key("bisagra de 3") != cache.cache_key("bisagra de 4")
