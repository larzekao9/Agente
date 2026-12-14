"""Fragmentos vectoriales y caché de consultas al ARM."""

from typing import Any

from nova.arm import cache
from nova.arm.client import ArmOrderSystem
from nova.arm.schemas import Producto
from nova.config import get_settings
from nova.context.transcript import recall, refers_back
from nova.context.vectors import CHUNK_CHARS, fragments
from nova.execution.brain import Action, correct_actions, describe_situation
from nova.execution.rescate import ensure_not_repeated


def test_long_messages_are_split_between_sentences() -> None:
    text = " ".join(f"Esta es la frase número {i} del relato." for i in range(40))
    pieces = fragments(text)
    assert len(pieces) > 1 and all(len(p) <= CHUNK_CHARS for p in pieces)
    assert fragments("sí") == [] and fragments("hola") == []


def test_fragments_found_by_vectors_go_before_the_recent_talk() -> None:
    talk = [{"role": "user", "content": f"mensaje {i}"} for i in range(20)]
    lines = recall(talk, "lo del portón", related=["user: busco un candado", "user: mensaje 19"])
    assert lines[0] == "user: busco un candado"
    assert lines.count("user: mensaje 19") == 1 and len(lines) == 9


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


def test_a_repeated_question_is_not_read_as_discard() -> None:
    fixed = correct_actions([Action(accion="descartar")], "aceptan devoluciones ?")
    assert [a.accion for a in fixed] == ["politica"]
    again = correct_actions([Action(accion="conversar")], "tienen bisagras?")
    assert [(a.accion, a.producto) for a in again] == [("buscar", "bisagras")]


def test_a_short_policy_question_is_only_that() -> None:
    noisy = [Action(accion="horario"), Action(accion="estado_pedido")]
    fixed = correct_actions(noisy, "aceptan devoluciones ?")
    assert [a.accion for a in fixed] == ["politica"]


def test_a_repeated_policy_answer_is_given_again() -> None:
    reply = "Aceptamos cambios dentro de los 7 días. ¿Le ayudo con algo más?"
    again, _, changed = ensure_not_repeated(reply, reply, tropiezos=0, ancla=None)
    assert not changed and "7 días" in again


def test_older_lines_reach_the_decision_when_the_customer_goes_back() -> None:
    situation = describe_situation(
        cart=None,
        last_products=[],
        saved_interest=[],
        history=[f"user: {i}" for i in range(12)],
        earlier=["user: busco un candado para mi portón"],
    )
    assert "candado" in situation
    assert refers_back("lo del portón que vimos") and not refers_back("tienen bisagras?")
