"""Pruebas añadidas durante el retiro del cerebro antiguo (Fases 0-6)."""

from __future__ import annotations

from typing import Any

import pytest

from nova.agente.cerebro import turno_con_herramientas
from nova.agente.herramientas import TOOLS, Turno, ejecutar
from nova.config import Settings
from nova.memory.long_term import ERASE_PHRASE
from nova.ops.degradation import DegradationMode
from nova.orchestration import turn_service
from nova.orchestration.sin_cerebro import responder_sin_cerebro
from tests.apoyo_fusion import IA, ArmFisico, Cliente, Kapso
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto


async def test_fase0_pedido_creado_guarda_codigo_en_evento() -> None:
    """Al crear un pedido, el evento `pedido_creado` debe guardar su código."""
    cliente = Cliente()
    await cliente.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Prueba Fase 0')")
    arm = ArmFisico()
    kapso = Kapso()
    try:
        # Turno 1: armar pedido
        await cliente.escribe("Quiero una llave de paso 1/2 para recoger, a nombre de Ana")
        ia1 = IA(
            herramienta(
                "armar_pedido",
                items=[{"producto_id": "PL-001", "cantidad": 1}],
                entrega="recojo",
                nombre="Ana",
            ),
            texto("Aquí tiene su resumen, ¿confirma?"),
        )
        await cliente.turno(ia1, kapso, arm)

        # Turno 2: confirmar pedido
        await cliente.escribe("sí, confirmo")
        ia2 = IA(
            herramienta("confirmar_pedido"),
            texto("Listo, su pedido fue creado."),
        )
        await cliente.turno(ia2, kapso, arm)

        assert len(arm.creados) == 1
        eventos = await cliente.sql(
            "SELECT kind, payload FROM conversation_events "
            "WHERE tenant_id = %s AND kind = 'pedido_creado'"
        )
        assert len(eventos) == 1
        codigos = eventos[0]["payload"]["codigos"]
        assert codigos == ["P-0100"], f"Se esperaba ['P-0100'], llegó {codigos!r}"
    finally:
        await cliente.limpiar()


# ==============================================================================
# Fase 2 — Emergencias sin cerebro, solo lectura y avisos de memoria
# ==============================================================================

_PNG_MINIMO = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.mark.parametrize(
    ("modo", "motivo", "espera_handoff"),
    [
        (DegradationMode.OFF, "", False),
        (DegradationMode.HUMAN_ONLY, "", True),
        (DegradationMode.NO_LLM, "", True),
        (DegradationMode.NORMAL, "sin_arm", True),
    ],
)
@pytest.mark.parametrize("trato", ["usted", "tu"])
async def test_fase2_responder_sin_cerebro_modos_y_claves(
    modo: DegradationMode, motivo: str, espera_handoff: bool, trato: str
) -> None:
    """Cada modo devuelve las mismas claves que turno_con_herramientas y respeta agent_trato."""
    settings = Settings(
        agent_mode="herramientas",
        model_provider="anthropic",
        agent_trato=trato,  # type: ignore[arg-type]
    )
    res = responder_sin_cerebro(modo, settings, motivo=motivo)
    ref = await turno_con_herramientas(
        gateway=Claude(texto("Hola.")),
        arm=Arm(),
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m1",
        user_input="Hola",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )
    faltantes = set(ref.keys()) - set(res.keys())
    assert not faltantes, f"Faltan claves en responder_sin_cerebro: {faltantes}"
    assert res["handoff_requested"] is espera_handoff
    assert res["reply_text"].strip()
    if modo == DegradationMode.NO_LLM:
        assert "1)" not in res["reply_text"]
        assert "2)" not in res["reply_text"]
        assert "3)" not in res["reply_text"]
        assert "opciones rápidas" not in res["reply_text"]
    if trato == "tu":
        assert any(w in res["reply_text"].lower() for w in ("te ", "intenta "))
    else:
        assert any(w in res["reply_text"].lower() for w in ("le ", "intente "))


def _escrituras_arm(arm: Arm) -> int:
    return (
        len(arm.creados)
        + len(arm.modificados)
        + len(arm.cancelados)
        + len(arm.comprobantes)
        + len(arm.pagos_envio)
        + len(arm.recojos)
        + len(arm.datos_delivery)
    )


async def test_fase2_solo_lectura_bloquea_escrituras_en_ejecutar_y_permite_persona() -> None:
    """En solo_lectura, ejecutar() rechaza escrituras y armar_pedido; permite pasar_a_persona."""
    arm = Arm()
    t = Turno(
        arm=arm,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m1",
        texto_cliente="sí",
        carrito={"lineas": [{"id": "PL-001", "cantidad": 1}], "entrega": "recojo", "total_bs": 38},
        pendiente={"cancelar": "P-0100"},
        resumen_previo=True,
        solo_lectura=True,
    )
    bloqueadas: list[tuple[str, dict[str, Any]]] = [
        (
            "armar_pedido",
            {"items": [{"producto_id": "PL-001", "cantidad": 1}], "entrega": "recojo"},
        ),
        ("confirmar_pedido", {}),
        (
            "modificar_pedido",
            {"codigo": "P-0100", "items": [{"producto_id": "PL-001", "cantidad": 2}]},
        ),
        ("cancelar_pedido", {"codigo": "P-0100"}),
        ("pedir_devolucion", {"codigo": "P-0100", "motivo": "dañado"}),
        ("datos_de_envio", {"texto": "Av. Arce 123"}),
        ("pago_del_envio", {"codigo": "P-0100", "modalidad": "directo"}),
        ("pasar_a_recojo", {"codigo": "P-0100"}),
        ("registrar_comprobante", {}),
    ]
    for nombre, entrada in bloqueadas:
        res = await ejecutar(t, nombre, entrada)
        assert "solo lectura" in res.lower(), f"{nombre} no fue bloqueada: {res}"
    assert _escrituras_arm(arm) == 0

    # pasar_a_persona sigue permitida
    res_persona = await ejecutar(t, "pasar_a_persona", {"resumen": "Quiere comprar"})
    assert '"ok": true' in res_persona.lower()
    assert t.pasar_a_persona is True


async def test_fase2_solo_lectura_cero_escrituras_texto_boton_ubicacion_foto() -> None:
    """En read_only, un ARM falso registra 0 escrituras en texto, botón, ubicación y foto."""
    settings = Settings(agent_mode="herramientas", model_provider="anthropic")
    arm = Arm()

    # 1. Texto: Claude solo recibe herramientas permitidas (sin escrituras ni armar_pedido)
    tools_recibidas: list[str] = []

    class ClaudeInspeccion:
        async def tool_turn(self, **kw: Any) -> Any:
            tools_recibidas.extend(h["name"] for h in kw.get("tools", []))
            return texto("Tenemos llave de paso disponible.")

    res_txt = await turno_con_herramientas(
        gateway=ClaudeInspeccion(),
        arm=arm,
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-txt",
        user_input="¿Qué llaves tienen?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        solo_lectura=True,
    )
    assert "armar_pedido" not in tools_recibidas
    assert "confirmar_pedido" not in tools_recibidas
    assert "pasar_a_persona" in tools_recibidas
    assert len(tools_recibidas) < len(TOOLS)
    assert res_txt["handoff_requested"] is False

    # 2. Botón de envío
    res_btn = await turno_con_herramientas(
        gateway=Claude(),
        arm=arm,
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-btn",
        user_input="Pagar directo",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        button_reply_id="envio:directo:P-0100",
        solo_lectura=True,
    )
    assert res_btn["handoff_requested"] is True

    # 3. Ubicación de delivery
    res_loc = await turno_con_herramientas(
        gateway=Claude(),
        arm=arm,
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-loc",
        user_input="https://maps.app.goo.gl/abc123",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        has_location=True,
        solo_lectura=True,
    )
    assert res_loc["handoff_requested"] is True

    # 4. Foto de comprobante
    res_foto = await turno_con_herramientas(
        gateway=Claude(),
        arm=arm,
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-foto",
        user_input="Ya pagué, ahí está mi comprobante",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        foto=_PNG_MINIMO,
        texto_pago=True,
        solo_lectura=True,
    )
    assert res_foto["handoff_requested"] is True
    assert _escrituras_arm(arm) == 0


@pytest.mark.parametrize(
    ("kind", "esperado"),
    [
        ("erased", "borré lo que recordaba"),
        ("erase_ask", ERASE_PHRASE),
        ("erase_no", "no borré nada"),
    ],
)
async def test_fase2_aviso_memoria_fijo_sin_claude(kind: str, esperado: str) -> None:
    """erased, erase_ask y erase_no contestan por código sin llamar a Claude."""
    settings = Settings(agent_mode="herramientas", model_provider="anthropic")
    claude = Claude()
    res = await turno_con_herramientas(
        gateway=claude,
        arm=Arm(),
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-mem",
        user_input="borra mis datos",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        aviso_memoria={"kind": kind},
    )
    assert claude.vueltas == 0
    assert esperado in res["reply_text"]
    assert res["handoff_requested"] is False


@pytest.mark.parametrize(
    ("aviso", "texto_en_sistema"),
    [
        (
            {"kind": "paused", "label": "llave de paso"},
            "dejaste en pausa el pedido de llave de paso",
        ),
        ({"kind": "resumed"}, "acaba de retomar el pedido que tenía en pausa"),
        (
            {"kind": "choose", "options": [{"label": "llave"}, {"label": "teflón"}]},
            "1. llave, 2. teflón",
        ),
        (
            {
                "kind": "repeat",
                "lineas": [{"cantidad": 2, "nombre": "Cinta teflón"}],
                "entrega": "recojo",
            },
            "2 × Cinta teflón",
        ),
    ],
)
async def test_fase2_aviso_memoria_en_sistema(aviso: dict[str, Any], texto_en_sistema: str) -> None:
    """paused, resumed, choose y repeat añaden una línea al bloque dinámico de _sistema."""
    settings = Settings(agent_mode="herramientas", model_provider="anthropic")
    claude = Claude(texto("Entendido, seguimos."))
    await turno_con_herramientas(
        gateway=claude,
        arm=Arm(),
        settings=settings,
        tenant_id="t",
        resource_id="wa:+59170000001",
        message_id="m-mem-sys",
        user_input="seguimos",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        aviso_memoria=aviso,
    )
    assert claude.vueltas == 1
    assert texto_en_sistema in claude.sistema


def test_fase4_texto_y_build_resource_id() -> None:
    """Pruebas portadas de helpers compartidos (`nova.texto` y `nova.arm.identidad`)."""
    from nova.arm.identidad import build_resource_id
    from nova.texto import normalize, product_tokens

    assert normalize("  Píntura   Azúl  ") == "pintura azul"
    assert product_tokens(normalize("quiero 2 candados de acero")) == ["candados", "acero"]
    assert build_resource_id(phone_number="+591 7000-0001") == "wa:+59170000001"
    assert build_resource_id(phone_number=None, business_scoped_user_id="bs_123") == "bsuid:bs_123"
    with pytest.raises(ValueError):
        build_resource_id(phone_number=None, business_scoped_user_id=None)


# ==============================================================================
# Auditoría del retiro — lo que el cliente dejó a medias no se pierde
# ==============================================================================


async def _nuevo_cliente() -> Cliente:
    cliente = Cliente()
    await cliente.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Auditoría retiro')")
    return cliente


async def _arma(cliente: Cliente, kapso: Kapso, arm: ArmFisico, producto: str, dicho: str) -> None:
    await cliente.escribe(dicho)
    ia = IA(
        herramienta(
            "armar_pedido",
            items=[{"producto_id": producto, "cantidad": 1}],
            entrega="recojo",
            nombre="Ana",
        ),
        texto("¿Confirma?"),
    )
    await cliente.turno(ia, kapso, arm)


async def _temas(cliente: Cliente) -> list[tuple[str, list[str]]]:
    """(estado, ids de productos en el carrito) de cada tema, del más antiguo al más nuevo."""
    filas = await cliente.sql(
        "SELECT status, data FROM conversation_topics WHERE tenant_id = %s ORDER BY id"
    )
    return [
        (
            str(f["status"]),
            [ln["id"] for ln in (f["data"].get("pending_cart") or {}).get("lineas") or []],
        )
        for f in filas
    ]


@pytest.mark.parametrize("modo", ["off", "no_llm", "human_only", "read_only"])
async def test_el_carrito_sobrevive_a_una_emergencia(modo: str) -> None:
    cliente, kapso, arm = await _nuevo_cliente(), Kapso(), ArmFisico()
    try:
        await _arma(cliente, kapso, arm, "PL-001", "Una llave de paso para recoger, soy Ana")
        await cliente.sql(
            "INSERT INTO runtime_controls (tenant_id, degradation_mode) VALUES (%s, %s)", modo
        )
        await cliente.escribe("¿Sigue ahí mi pedido?")
        await cliente.turno(IA(), kapso, arm)
        assert await _temas(cliente) == [("activo", ["PL-001"])]
    finally:
        await cliente.limpiar()


async def test_el_carrito_sobrevive_si_falla_la_ia_y_pasa_a_persona(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_espera(*_: Any) -> None:
        return None

    monkeypatch.setattr(turn_service, "_esperar_si_se_puede", no_espera)
    cliente, kapso, arm = await _nuevo_cliente(), Kapso(), ArmFisico()
    try:
        await _arma(cliente, kapso, arm, "PL-001", "Una llave de paso para recoger, soy Ana")
        ia = IA()
        ia.falla_el_turno = True
        await cliente.escribe("¿Tienen teflón?")
        res = await cliente.turno(ia, kapso, arm)
        assert res["handoff_requested"] is True
        assert await _temas(cliente) == [("activo", ["PL-001"])]
    finally:
        await cliente.limpiar()


@pytest.mark.parametrize(("respuesta", "retomado"), [("1", "PL-001"), ("2", "PL-005")])
async def test_elige_cual_pedido_en_pausa_retomar(respuesta: str, retomado: str) -> None:
    cliente, kapso, arm = await _nuevo_cliente(), Kapso(), ArmFisico()
    try:
        for producto, dicho in (
            ("PL-001", "Una llave de paso para recoger, soy Ana"),
            ("PL-005", "Un teflón para recoger, soy Ana"),
        ):
            await _arma(cliente, kapso, arm, producto, dicho)
            await cliente.escribe("déjalo para después")
            await cliente.turno(IA(texto("Queda en pausa.")), kapso, arm)
        await cliente.escribe("volvamos a lo de antes")
        await cliente.turno(IA(texto("¿Cuál retomamos?")), kapso, arm)
        await cliente.escribe(respuesta)
        await cliente.turno(IA(texto("Retomamos ese pedido.")), kapso, arm)
        temas = await _temas(cliente)
        assert ("activo", [retomado]) in temas
        assert [e for e, _ in temas].count("en_pausa") == 1
    finally:
        await cliente.limpiar()
