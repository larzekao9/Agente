"""Tarea 8: La IA entiende varias intenciones, redacta con hechos del ARM y el código verifica."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nova.arm.schemas import (
    Item5,
    MetodosPagoItem,
    Pedido,
    SalidaInformacionNegocio,
)
from nova.execution.output_verifier import verify_output_text
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class _FakeArmTask8:
    def __init__(self) -> None:
        self.write_calls: list[str] = []

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferretería Prueba",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. América 450",
            ubicacionLink="https://maps.google.com/?q=-17.37,-66.15",
            horarioTexto="Lunes a sábado 08:00 a 18:00",
            recojoDireccion="Av. América 450",
            recojoHorario="Lunes a sábado 08:00 a 18:00",
            metodosPago=[
                MetodosPagoItem(
                    tipo="qr",
                    nombre="QR Banco Unión",
                    detalle="Titular Ferretería Prueba · Cta 100022334455",
                ),
                MetodosPagoItem(tipo="efectivo", nombre="Efectivo", detalle="Pago en tienda"),
            ],
            qr=None,
        )

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Pedido]:
        return [
            Pedido(
                codigo="P-0007",
                estado="pendiente",
                situacion="Esperando comprobante",
                tipoEntrega="delivery",
                zona=None,
                entrega="pendiente",
                items=[
                    Item5(
                        productoId="MART-01",
                        nombre="Martillo",
                        cantidad=1,
                        precio_unitario_bs=10,
                        subtotal_bs=10,
                    )
                ],
                total_bs=85.0,
            )
        ]

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 2) -> list[Any]:
        return []

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Any]:
        return []

    async def create_order(self, **kwargs: Any) -> Any:
        self.write_calls.append("create_order")
        raise AssertionError("No debe escribir en READ_ONLY")


class _ScriptedAiGateway:
    """Simula un LLM realista para NLU (`json_mode=True`) y NLG (`json_mode=False`)."""

    def __init__(
        self,
        *,
        nlu_response: dict[str, Any] | None = None,
        nlg_reply: str = "",
        model_name: str = "qwen3:8b",
    ) -> None:
        self._nlu = nlu_response
        self._nlg = nlg_reply
        self._model = model_name
        self.calls: int = 0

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
        if json_mode:
            payload = self._nlu or {"intents": [{"intent": "fuera_de_tema", "query": ""}]}
            return ChatResponse(
                content=json.dumps(payload, ensure_ascii=False),
                model_used=model or "llama3.2:latest",
                used_fallback=False,
            )
        return ChatResponse(
            content=self._nlg,
            model_used=self._model,
            used_fallback=False,
        )


def test_output_verifier_extended_checks() -> None:
    facts = (
        "Horario: Lunes a sábado 08:00 a 18:00. "
        "Cambios en 7 días. Tel: 71234567. "
        "Mapa: https://maps.google.com/?q=-17.37,-66.15"
    )
    ok_res = verify_output_text(
        "Atendemos de 08:00 a 18:00 y aceptamos cambios en 7 días.",
        authorized_amounts_bs=set(),
        authorized_order_codes=set(),
        authorized_facts_text=facts,
    )
    assert ok_res.ok

    bad_time = verify_output_text(
        "Atendemos hasta las 22:00.",
        authorized_amounts_bs=set(),
        authorized_order_codes=set(),
        authorized_facts_text=facts,
    )
    assert not bad_time.ok and "ungrounded_time" in bad_time.violations

    bad_deadline = verify_output_text(
        "Tienes 30 días para cambiar.",
        authorized_amounts_bs=set(),
        authorized_order_codes=set(),
        authorized_facts_text=facts,
    )
    assert not bad_deadline.ok and "ungrounded_deadline" in bad_deadline.violations

    bad_account = verify_output_text(
        "Transfiere a la cuenta 999988887777.",
        authorized_amounts_bs=set(),
        authorized_order_codes=set(),
        authorized_facts_text=facts,
    )
    assert not bad_account.ok and "ungrounded_phone_or_account" in bad_account.violations

    bad_url = verify_output_text(
        "Mira https://sitio-inventado.example/pago",
        authorized_amounts_bs=set(),
        authorized_order_codes=set(),
        authorized_facts_text=facts,
    )
    assert not bad_url.ok and "ungrounded_url" in bad_url.violations


async def test_task8_four_table_cases_and_model_used() -> None:
    arm = _FakeArmTask8()

    # 1) "ya pague" -> pide la foto del comprobante del pedido pendiente P-0007
    gw1 = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "ya_pague", "query": "ya pague"}]},
        nlg_reply=(
            "¡Gracias por avisar! Por favor envíame la foto del comprobante de tu pedido "
            "P-0007 (Bs 85.00) para que nuestro equipo lo valide."
        ),
        model_name="qwen3:8b",
    )
    g1 = build_nova_graph(gateway=gw1, arm=arm)  # type: ignore[arg-type]
    r1 = await run_agent_turn(
        g1,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-1",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="ya pague",
    )
    assert "P-0007" in r1["reply_text"] and "comprobante" in r1["reply_text"].lower()
    assert r1["model_used"] == "qwen3:8b"
    assert not r1["used_fallback"]

    # 2) "gracias" -> contesta la cortesía naturalmente
    gw2 = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "cortesia", "query": "gracias"}]},
        nlg_reply="¡Con mucho gusto! Si necesitas algo más en Ferretería Prueba, escríbeme.",
        model_name="qwen3:8b",
    )
    g2 = build_nova_graph(gateway=gw2, arm=arm)  # type: ignore[arg-type]
    r2 = await run_agent_turn(
        g2,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-2",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="gracias",
    )
    assert "gusto" in r2["reply_text"].lower()
    assert r2["model_used"] == "qwen3:8b"

    # 3) "que horario tienen y como pago?" -> responde LAS DOS + bloque exacto de pagos del ARM
    gw3 = _ScriptedAiGateway(
        nlu_response={
            "intents": [
                {"intent": "horario", "query": ""},
                {"intent": "formas_pago", "query": ""},
            ]
        },
        nlg_reply=(
            "Atendemos de lunes a sábado de 08:00 a 18:00. "
            "Aquí tienes nuestras formas de pago disponibles:"
        ),
        model_name="qwen3:8b",
    )
    g3 = build_nova_graph(gateway=gw3, arm=arm)  # type: ignore[arg-type]
    r3 = await run_agent_turn(
        g3,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-3",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="que horario tienen y como pago?",
    )
    assert "08:00 a 18:00" in r3["reply_text"]
    assert "QR Banco Unión" in r3["reply_text"]
    assert "100022334455" in r3["reply_text"]
    assert r3["model_used"] == "qwen3:8b"

    # 4) "el envio cuanto sale a zona norte?" -> explica que se cotiza después de pagar el pedido
    gw4 = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "envio", "query": "zona norte"}]},
        nlg_reply=(
            "El delivery se cotiza después de pagar el pedido: apenas aprobemos tu pago, "
            "nos pasas tu ubicación y teléfono para cotizarte el envío a Zona Norte."
        ),
        model_name="qwen3:8b",
    )
    g4 = build_nova_graph(gateway=gw4, arm=arm)  # type: ignore[arg-type]
    r4 = await run_agent_turn(
        g4,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-4",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="el envio cuanto sale a zona norte?",
    )
    assert "después de pagar" in r4["reply_text"].lower()
    assert "no encontré" not in r4["reply_text"].lower()
    assert r4["model_used"] == "qwen3:8b"


@pytest.mark.parametrize(
    "phrasing",
    [
        "¿A qué hora abren?",
        "¿En qué horarios atienden?",
        "¿Hasta qué hora están abiertos?",
    ],
)
async def test_task8_same_question_three_phrasings(phrasing: str) -> None:
    arm = _FakeArmTask8()
    gw = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "horario", "query": ""}]},
        nlg_reply="Nuestro horario es de lunes a sábado de 08:00 a 18:00.",
        model_name="qwen3:8b",
    )
    graph = build_nova_graph(gateway=gw, arm=arm)  # type: ignore[arg-type]
    r = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id=f"t8-p-{hash(phrasing)}",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input=phrasing,
    )
    assert "08:00 a 18:00" in r["reply_text"]
    assert r["model_used"] == "qwen3:8b"


@pytest.mark.parametrize(
    ("bad_draft", "forbidden_token"),
    [
        ("Atendemos de 08:00 a 18:00 y el envío cuesta Bs 999.00.", "999"),
        ("Atendemos de 08:00 a 22:00 todos los días.", "22:00"),
        ("Atendemos de 08:00 a 18:00, deposita a la cuenta 999988887777.", "999988887777"),
    ],
)
async def test_task8_hallucinating_model_triggers_code_fallback(
    bad_draft: str, forbidden_token: str
) -> None:
    arm = _FakeArmTask8()
    gw = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "horario", "query": ""}]},
        nlg_reply=bad_draft,
        model_name="qwen3:8b",
    )
    graph = build_nova_graph(gateway=gw, arm=arm)  # type: ignore[arg-type]
    r = await run_agent_turn(
        graph,
        tenant_id="ferreteria-prueba",
        conversation_id=f"t8-hall-{hash(bad_draft)}",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="¿cuál es el horario?",
    )
    assert forbidden_token not in r["reply_text"]
    assert "08:00 a 18:00" in r["reply_text"]
    assert r["used_fallback"] is True
    assert r["model_used"] == "code:fallback"


async def test_task8_out_of_topic_and_read_only_drafting() -> None:
    arm = _FakeArmTask8()

    # Sin hechos: la IA reconoce y orienta sin inventar datos del negocio
    gw_oot = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "fuera_de_tema", "query": "clima"}]},
        nlg_reply=(
            "¡Qué buen tema! Yo solo puedo ayudarte con productos, pedidos o pasarte con "
            "una persona del equipo de Ferretería Prueba."
        ),
        model_name="qwen3:8b",
    )
    g_oot = build_nova_graph(gateway=gw_oot, arm=arm)  # type: ignore[arg-type]
    r_oot = await run_agent_turn(
        g_oot,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-oot",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="¿va a llover hoy?",
    )
    assert r_oot["model_used"] == "qwen3:8b"
    assert "productos" in r_oot["reply_text"].lower()

    # READ_ONLY: la IA redacta pero 0 escrituras al ARM
    gw_ro = _ScriptedAiGateway(
        nlu_response={"intents": [{"intent": "pedido", "query": "1 martillo"}]},
        nlg_reply=(
            "En este momento solo puedo responder consultas informativas; no puedo registrar "
            "pedidos ahora mismo."
        ),
        model_name="qwen3:8b",
    )
    g_ro = build_nova_graph(gateway=gw_ro, arm=arm)  # type: ignore[arg-type]
    r_ro = await run_agent_turn(
        g_ro,
        tenant_id="ferreteria-prueba",
        conversation_id="t8-ro",
        customer_id="u1",
        resource_id="wa:+59170000001",
        user_input="quiero 1 martillo",
        degradation_mode="read_only",
    )
    assert arm.write_calls == []
    assert r_ro["model_used"] == "qwen3:8b"
    assert "informativas" in r_ro["reply_text"].lower()
