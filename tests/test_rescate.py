"""Pruebas de Fase 1 (PLAN_ATENCION_ROBUSTA.md): rescate, ancla, referencias y redacción."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from nova.arm.schemas import (
    Item1,
    Producto,
    SalidaCotizarCarrito,
    SalidaInformacionNegocio,
)
from nova.execution.commerce_flow import normalize, only_points
from nova.execution.nlu_nlg import strip_ungrounded_uses, tidy_draft
from nova.execution.rescate import (
    build_anchor,
    ensure_next_step,
    ensure_not_repeated,
    is_bare_assent,
    is_gibberish,
    is_insult,
    resolve_product_reference,
)
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class _FakeArmRescate:
    def __init__(self) -> None:
        self.catalog = [
            Producto(
                id="BIS-03",
                nombre='Bisagra 3"',
                marca="Stanley",
                descripcion="Bisagra de acero 3 pulgadas",
                precio_bs=12.0,
                stock=20,
                categoria="Bisagras",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            ),
            Producto(
                id="BIS-04",
                nombre='Bisagra 4"',
                marca="Stanley",
                descripcion="Bisagra de acero 4 pulgadas",
                precio_bs=18.0,
                stock=15,
                categoria="Bisagras",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            ),
            Producto(
                id="MART-01",
                nombre="Martillo carpintero",
                marca="Truper",
                descripcion="Mango de madera",
                precio_bs=45.0,
                stock=10,
                categoria="Herramientas",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            ),
            Producto(
                id="PINT-01",
                nombre="Pintura blanca 1L",
                marca="Monopol",
                descripcion="Látex lavable",
                precio_bs=55.0,
                stock=8,
                categoria="Pintura",
                precio_mayoreo_desde_unidades=10,
                atributos={},
            ),
        ]

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferretería Norte",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. Central 100",
            ubicacionLink="",
            horarioTexto="Lunes a sábado 08:00 a 18:00",
            recojoDireccion="Av. Central 100",
            recojoHorario="Lunes a sábado 08:00 a 18:00",
            metodosPago=[],
            qr=None,
        )

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Producto]:
        if not query:
            return self.catalog[:limit]
        q = normalize(query)
        words = [w.rstrip("s") for w in q.split() if len(w) >= 2]
        out = [
            p
            for p in self.catalog
            if all(w in normalize(f"{p.nombre} {p.categoria} {p.descripcion}") for w in words)
        ]
        if not out and words:
            out = [
                p
                for p in self.catalog
                if any(w in normalize(f"{p.nombre} {p.categoria}") for w in words)
            ]
        return out[:limit]

    async def quote_cart(
        self,
        *,
        tenant_id: str,
        items: list[tuple[str, int]],
        delivery_type: str,
        zone: str | None = None,
    ) -> SalidaCotizarCarrito:
        by_id = {p.id: p for p in self.catalog}
        out_items: list[Item1] = []
        subtotal = 0.0
        for pid, qty in items:
            p = by_id[pid]
            sub = float(p.precio_bs) * qty
            subtotal += sub
            out_items.append(
                Item1(
                    productoId=p.id,
                    nombre=p.nombre,
                    cantidad=qty,
                    precioUnitarioBs=float(p.precio_bs),
                    subtotalBs=sub,
                )
            )
        return SalidaCotizarCarrito(
            items=out_items,
            subtotalBs=subtotal,
            costoEnvioBs=0.0,
            totalBs=subtotal,
            envioPorCotizar=(delivery_type == "delivery"),
            tipoEntrega=delivery_type,
        )

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Any]:
        return []

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 2) -> list[Any]:
        return []


class _FallbackStubGateway:
    """Stub determinista: simula el ruteo de qwen3 para 'pollo' y falla en el resto."""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        if json_mode and 'MENSAJE: "pollo"' in messages[-1].content:
            return ChatResponse(
                content='{"acciones": [{"accion": "buscar", "producto": "pollo"}]}',
                model_used=model or "stub",
                used_fallback=False,
            )
        return ChatResponse(content="{", model_used=model or "stub", used_fallback=False)


def test_tidy_draft_preserves_newlines_and_strips_copied_desc() -> None:
    # §1.6: "Te atiende..." conserva su renglón
    greet = tidy_draft("¡Hola! ¿En qué te ayudo?\nTe atiende Ferretería Norte.", [])
    assert greet == "¡Hola! ¿En qué te ayudo?\nTe atiende Ferretería Norte."

    # §1.6: quita frases que copian la descripción que sale debajo
    block = ['- Bisagra 3" (BIS-03): Bs 12.00 — Bisagra de acero 3 pulgadas']
    cleaned = tidy_draft(
        "Aquí tienes las opciones. Esta es una bisagra de acero de 3 pulgadas.",
        block,
    )
    assert cleaned == "Aquí tienes las opciones."


def test_strip_ungrounded_uses_removes_invented_claims() -> None:
    known = 'Bisagra 3" (BIS-03): Bs 12.00 — Bisagra de acero 3 pulgadas'
    cleaned = strip_ungrounded_uses(
        "Tenemos esta opción. Es ideal para tornillos pesados.",
        known,
    )
    assert "tornillos" not in cleaned.lower()
    assert "Tenemos esta opción." in cleaned

    # Si el uso SÍ está en los hechos, se conserva
    grounded = strip_ungrounded_uses(
        "Es ideal para puertas de madera.",
        "Bisagra de acero ideal para puertas de madera.",
    )
    assert "puertas de madera" in grounded.lower()


def test_detectors_and_references() -> None:
    assert is_gibberish("jsjsjs")
    assert is_gibberish("asdf")
    assert not is_gibberish("1")
    assert is_insult("eres un inutil")

    seen = [
        {"id": "BIS-03", "nombre": 'Bisagra 3"', "precio_bs": 12.0},
        {"id": "BIS-04", "nombre": 'Bisagra 4"', "precio_bs": 18.0},
    ]
    prod1, amb1 = resolve_product_reference("cuanto la primera", seen)
    assert prod1 is not None and prod1["id"] == "BIS-03" and not amb1

    prod_other, amb_other = resolve_product_reference(
        "dame la otra", seen, last_focused_id="BIS-03"
    )
    assert prod_other is not None and prod_other["id"] == "BIS-04" and not amb_other

    prod_vague, amb_vague = resolve_product_reference("dame 2", seen)
    assert prod_vague is None and amb_vague is True


def test_ensure_not_repeated_always_changes_reply() -> None:
    ancla = {
        "tema": "productos",
        "etiqueta": "las bisagras",
        "pregunta": '¿te interesa Bisagra 3" o Bisagra 4"?',
        "opciones": ['Bisagra 3"', 'Bisagra 4"'],
    }
    prev = 'No te entendí bien. Estábamos con las bisagras, ¿te interesa Bisagra 3" o Bisagra 4"?'
    r1, t1, changed1 = ensure_not_repeated(prev, prev, tropiezos=1, ancla=ancla)
    assert changed1 and normalize(r1) != normalize(prev) and t1 == 2
    assert "1." in r1 and "Otra cosa" in r1

    r2, t2, changed2 = ensure_not_repeated(r1, r1, tropiezos=t1, ancla=ancla)
    assert changed2 and normalize(r2) != normalize(r1) and t2 >= 3
    assert "persona" in r2.lower()


async def test_stress_conversation_never_repeats_and_always_has_next_step() -> None:
    """Charla de criterio de cierre de Fase 1 (PLAN_ATENCION_ROBUSTA.md)."""
    graph = build_nova_graph(
        gateway=_FallbackStubGateway(),  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        arm=_FakeArmRescate(),  # type: ignore[arg-type]
    )
    turns = [
        "hola",
        "tenes bisagras?",
        "jsjsjs",
        "cuanto la primera",
        "pollo",
        "eres un inutil",
        "dame la otra",
        "no se",
        "quiero cancelar",
        "asdf",
    ]
    replies: list[str] = []
    for i, msg in enumerate(turns, 1):
        out = await run_agent_turn(
            graph,
            tenant_id="ferreteria-norte",
            conversation_id="stress-f1",
            customer_id="c1",
            resource_id="wa:+59170000001",
            message_id=f"m-{i}",
            user_input=msg,
        )
        reply = str(out["reply_text"])
        if replies:
            assert normalize(reply) != normalize(replies[-1]), f"Repitió en turno {i} ({msg!r})"
        # Toda respuesta deja un siguiente paso (pregunta, opciones o persona)
        assert any(
            tok in reply.lower() for tok in ("?", "1.", "persona", "prefieres", "recoges")
        ), f"Sin siguiente paso en turno {i} ({msg!r}): {reply}"
        replies.append(reply)

    # Verificaciones específicas de cada fila de la tabla
    assert 'Bisagra 3"' in replies[3] and 'Bisagra 4"' not in replies[3]  # cuanto la primera
    assert "no vendemos pollo" in replies[4].lower()
    assert "herramientas" in replies[4].lower() or "pintura" in replies[4].lower()
    assert "lamento" in replies[5].lower()  # eres un inutil
    assert 'Bisagra 4"' in replies[6]  # dame la otra
    assert "no tienes pedidos activos para cancelar" in replies[8].lower()
    assert "ferretería norte" not in replies[2].lower()  # jsjsjs no repite nombre del negocio
    assert "ferretería norte" not in replies[9].lower()  # asdf no repite nombre del negocio


async def test_three_gibberish_messages_offer_human_and_preserve_cart_and_anchor() -> None:
    graph = build_nova_graph(
        gateway=_FallbackStubGateway(),  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        arm=_FakeArmRescate(),  # type: ignore[arg-type]
    )
    # 1. Armar carrito con 1 martillo
    r0 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="trop-3",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="t0",
        user_input="quiero 1 martillo",
    )
    assert r0["pending_cart"] is not None
    assert r0["ancla"] is not None

    # 2. Tres mensajes sin sentido seguidos
    r1 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="trop-3",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="t1",
        user_input="jsjsjs",
    )
    assert r1["tropiezos"] == 1
    assert r1["pending_cart"] is not None and r1["ancla"] is not None

    r2 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="trop-3",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="t2",
        user_input="asdf",
    )
    assert r2["tropiezos"] == 2
    assert "1." in r2["reply_text"]
    assert r2["pending_cart"] is not None and r2["ancla"] is not None

    r3 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="trop-3",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="t3",
        user_input="qwer",
    )
    assert r3["tropiezos"] == 3
    assert "persona" in r3["reply_text"].lower()
    # Carrito y ancla siguen intactos
    assert r3["pending_cart"] is not None and len(r3["pending_cart"]["lineas"]) == 1
    assert r3["ancla"] is not None


async def test_dame_2_with_two_bisagras_asks_which_one() -> None:
    graph = build_nova_graph(
        gateway=_FallbackStubGateway(),  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        arm=_FakeArmRescate(),  # type: ignore[arg-type]
    )
    await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="ambig-2",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="a1",
        user_input="tenes bisagras?",
    )
    r = await run_agent_turn(
        graph,
        tenant_id="ferreteria-norte",
        conversation_id="ambig-2",
        customer_id="c1",
        resource_id="wa:+59170000001",
        message_id="a2",
        user_input="dame 2",
    )
    # No debe elegir la de 3" sin preguntar: debe pedir cuál prefiere
    assert 'Bisagra 3"' in r["reply_text"] and 'Bisagra 4"' in r["reply_text"]
    assert r["pending_cart"] is not None and r["pending_cart"].get("disambiguation") is not None


def test_asking_again_for_data_repeats_it_instead_of_not_understanding() -> None:
    cart = "Tu carrito:\n- 1 × Taladro (Bs 420.00 c/u)\n¿Confirmas?"
    reply, stumbles, rescued = ensure_not_repeated(cart, cart, tropiezos=0, ancla=None)
    assert cart in reply and reply != cart and stumbles == 0 and not rescued


def test_the_cart_question_is_dropped_once_there_is_no_cart() -> None:
    old = {"tema": "carrito", "etiqueta": "tu carrito", "pregunta": "¿lo recoges?"}
    assert (
        build_anchor(
            action="cart_cancelled", pending_cart=None, last_products=[], previous_anchor=old
        )
        is None
    )
    assert (
        ensure_next_step("Abrimos a las 8:00.") == "Abrimos a las 8:00.\n\n¿Te ayudo con algo más?"
    )


def test_ok_is_not_a_choice_between_two_products() -> None:
    assert is_bare_assent("ok") and is_bare_assent("ya, dale")
    assert not is_bare_assent("la primera") and not is_bare_assent("dame 2")


def test_pointing_at_what_was_shown_is_not_a_product_name() -> None:
    assert only_points("esas salian") and only_points("cuanto cuestan esos")
    assert not only_points("esas bisagras") and not only_points("pollo")
