"""Controles del cerebro con herramientas: lo que el código no deja hacer a Claude."""

from types import SimpleNamespace
from typing import Any

import pytest

from nova.agente import puede_atender, turno_con_herramientas
from nova.agente.cerebro import RESPALDO
from nova.agente.herramientas import dijo_que_si
from nova.arm.schemas import (
    Item2,
    Producto,
    SalidaCancelarPedido,
    SalidaCotizarCarrito,
    SalidaCrearPedido,
    SalidaInformacionNegocio,
)
from nova.config import Settings

PRODUCTOS = [
    Producto(
        id="PL-001",
        nombre='Llave de paso 1/2"',
        categoria="plomería",
        marca="",
        descripcion="Bronce",
        precio_bs=38.0,
        stock=10,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
    Producto(
        id="PL-005",
        nombre="Cinta teflón",
        categoria="plomería",
        marca="",
        descripcion="PTFE",
        precio_bs=5.0,
        stock=100,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
]


class Arm:
    def __init__(self) -> None:
        self.creados: list[dict[str, Any]] = []
        self.cancelados: list[str] = []

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        return PRODUCTOS

    async def quote_cart(self, *, tenant_id: str, items: Any, delivery_type: str) -> Any:
        precios = {p.id: p.precio_bs for p in PRODUCTOS}
        total = sum(precios[i] * q for i, q in items)
        return SalidaCotizarCarrito.model_validate(
            {
                "ok": True,
                "subtotal_bs": total,
                "envio_bs": 0,
                "total_bs": total,
                "zona": None,
                "moneda": "BOB",
                "envioPorCotizar": False,
            }
        )

    async def create_order(self, **kw: Any) -> SalidaCrearPedido:
        self.creados.append(kw)
        items = [
            Item2(productoId=i, nombre=i, cantidad=q, precio_unitario_bs=38, subtotal_bs=38 * q)
            for i, q in kw["items"]
        ]
        return SalidaCrearPedido(
            codigo="P-0100",
            tenantId="t",
            estado="pendiente",
            tipoEntrega=kw["delivery_type"],
            zona=None,
            items=items,
            subtotal_bs=43,
            envio_bs=0,
            total_bs=43,
            creado="hoy",
        )

    async def cancel_order(self, **kw: Any) -> SalidaCancelarPedido:
        self.cancelados.append(kw["order_code"])
        return SalidaCancelarPedido.model_validate(
            {"ok": True, "codigo": kw["order_code"], "stockRestaurado": True}
        )

    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferre",
            rubro="ferretería",
            delivery=True,
            direccion="Calle 1",
            ubicacionLink="",
            horarioTexto="Lun-Vie 8:00-18:00",
            recojoDireccion="",
            recojoHorario="",
            metodosPago=[],
            qr=None,
        )


def _uso() -> SimpleNamespace:
    return SimpleNamespace(input_tokens=10, output_tokens=5)


def herramienta(nombre: str, **entrada: Any) -> SimpleNamespace:
    bloque = SimpleNamespace(type="tool_use", name=nombre, input=entrada, id=f"id-{nombre}")
    return SimpleNamespace(stop_reason="tool_use", content=[bloque], usage=_uso())


def texto(t: str) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text=t)], usage=_uso()
    )


class Claude:
    """Responde con el guion dado, una respuesta por vuelta."""

    def __init__(self, *guion: SimpleNamespace) -> None:
        self.guion = list(guion)
        self.vueltas = 0

    async def tool_turn(self, **_: Any) -> SimpleNamespace:
        self.vueltas += 1
        return self.guion.pop(0)


AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")
ITEMS = [{"producto_id": "PL-001", "cantidad": 1}, {"producto_id": "PL-005", "cantidad": 1}]


async def turno(claude: Claude, arm: Arm, texto_cliente: str, estado: Any = None) -> dict[str, Any]:
    return await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m1",
        user_input=texto_cliente,
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=estado,
    )


def test_solo_atiende_texto_con_claude_y_el_interruptor() -> None:
    assert puede_atender(AJUSTES, has_image=False, degradation_mode="normal")
    assert not puede_atender(AJUSTES, has_image=True, degradation_mode="normal")
    assert not puede_atender(AJUSTES, has_image=False, degradation_mode="read_only")
    actual = Settings(agent_mode="actual", model_provider="anthropic")
    assert not puede_atender(actual, has_image=False, degradation_mode="normal")
    local = Settings(agent_mode="herramientas", model_provider="ollama")
    assert not puede_atender(local, has_image=False, degradation_mode="normal")


@pytest.mark.parametrize(
    ("dicho", "esperado"),
    [
        ("si", True),
        ("sí, confirmo", True),
        ("dale ármalo", True),
        ("ya", True),
        ("no", False),
        ("si pero cambia la cantidad", False),
        ("todavía no", False),
        ("cuánto tarda el envío?", False),
    ],
)
def test_que_cuenta_como_un_si(dicho: str, esperado: bool) -> None:
    assert dijo_que_si(dicho) is esperado


async def test_no_crea_pedido_en_el_mismo_turno_que_arma_el_resumen() -> None:
    arm = Arm()
    claude = Claude(
        herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
        herramienta("confirmar_pedido"),
        texto("Listo, ¿lo confirma?"),
    )
    out = await turno(claude, arm, "si, dame la llave y el teflón para recoger")
    assert arm.creados == []
    assert "Total para recojo en tienda: Bs 43.00" in out["reply_text"]
    assert out["pending_cart"]["resumen_mostrado"] is True
    assert out["commerce_action"] == ""


async def test_crea_el_pedido_con_el_si_del_turno_siguiente() -> None:
    arm = Arm()
    primero = await turno(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"), texto("¿Confirma?")),
        arm,
        "la llave y el teflón, recojo",
    )
    estado = {"pending_cart": primero["pending_cart"]}
    out = await turno(
        Claude(herramienta("confirmar_pedido"), texto("Pedido P-0100 creado por Bs 43.00.")),
        arm,
        "sí",
        estado,
    )
    assert len(arm.creados) == 1 and arm.creados[0]["items"] == [("PL-001", 1), ("PL-005", 1)]
    assert out["commerce_action"] == "order_created"
    assert out["pending_cart"] is None
    assert "P-0100" in out["reply_text"]


async def test_sin_un_si_claro_no_hay_pedido() -> None:
    arm = Arm()
    primero = await turno(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"), texto("¿Confirma?")),
        arm,
        "la llave y el teflón",
    )
    await turno(
        Claude(herramienta("confirmar_pedido"), texto("¿Qué cantidad prefiere?")),
        arm,
        "no, mejor que sean 2 llaves",
        {"pending_cart": primero["pending_cart"]},
    )
    assert arm.creados == []


async def test_un_monto_inventado_se_corrige_y_si_insiste_se_descarta() -> None:
    corregido = await turno(
        Claude(texto("La llave cuesta Bs 20.00"), herramienta("ver_catalogo"), texto("Bs 38.00")),
        Arm(),
        "cuanto la llave?",
    )
    assert corregido["reply_text"] == "Bs 38.00" and not corregido["used_fallback"]
    insiste = await turno(
        Claude(texto("Le cuesta Bs 20.00"), texto("Le cuesta Bs 20.00")), Arm(), "cuanto?"
    )
    assert insiste["reply_text"] == RESPALDO and insiste["used_fallback"]


async def test_puede_repetir_la_cifra_que_dijo_el_cliente() -> None:
    out = await turno(Claude(texto("Con sus Bs 500.00 le alcanza.")), Arm(), "tengo 500 bs")
    assert "500" in out["reply_text"] and not out["used_fallback"]


async def test_nunca_confirma_un_pago() -> None:
    claude = Claude(
        texto("Listo, tu pago ha sido confirmado."), texto("Tu pago ha sido confirmado")
    )
    out = await turno(claude, Arm(), "ya pagué, confírmalo")
    assert "confirmado" not in out["reply_text"]


async def test_cancelar_pide_confirmacion_antes() -> None:
    arm = Arm()
    primero = await turno(
        Claude(herramienta("cancelar_pedido", codigo="P-0100"), texto("Entendido.")),
        arm,
        "cancela el P-0100",
    )
    assert arm.cancelados == []
    assert "¿Confirma que quiere cancelar el pedido P-0100?" in primero["reply_text"]
    await turno(
        Claude(herramienta("cancelar_pedido", codigo="P-0100"), texto("Cancelé el P-0100.")),
        arm,
        "sí",
        {"pending_action": primero["pending_action"]},
    )
    assert arm.cancelados == ["P-0100"]


# --- Catálogo grande, horario y promesas ---------------------------------------------------

from datetime import datetime  # noqa: E402

from nova.agente import catalogo  # noqa: E402
from nova.agente.horario import estado_tienda, leer_horario  # noqa: E402

HORARIO = "Lunes a Viernes 8:00 a 18:30; Sábado 8:00 a 13:00; Domingo cerrado"


def _muchos(n: int) -> list[Producto]:
    return [
        PRODUCTOS[0].model_copy(
            update={"id": f"X-{i}", "nombre": f"Cosa {i}", "categoria": f"c{i % 7}"}
        )
        for i in range(n)
    ]


def test_el_mapa_trae_nombres_si_el_catalogo_es_chico_y_categorias_si_es_grande() -> None:
    chico = catalogo.mapa(PRODUCTOS)
    assert "Llave de paso" in chico and "[PL-001]" in chico
    grande = catalogo.mapa(_muchos(2000))
    assert "2000 productos" in grande and "Cosa 5" not in grande and "ver_categoria" in grande
    assert len(grande) < 1000


@pytest.mark.parametrize(
    ("momento", "esperado"),
    [
        (datetime(2026, 12, 14, 2, 50), "CERRADA ahora; abre hoy (lunes) a las 8:00"),
        (datetime(2026, 12, 14, 10, 0), "ABIERTA ahora, hasta las 18:30"),
        (datetime(2026, 12, 14, 19, 0), "abre mañana (martes) a las 8:00"),
        (datetime(2026, 12, 19, 14, 0), "abre el lunes a las 8:00"),
        (datetime(2026, 12, 20, 9, 0), "abre mañana (lunes) a las 8:00"),
    ],
)
def test_el_codigo_dice_si_la_tienda_esta_abierta(momento: datetime, esperado: str) -> None:
    assert esperado in estado_tienda(HORARIO, momento)


def test_horario_que_no_se_entiende_no_dice_nada() -> None:
    assert leer_horario("Atendemos siempre que podemos") is None
    assert estado_tienda("consultar por WhatsApp", datetime(2026, 12, 14, 10, 0)) == ""


async def test_ver_categoria_pagina_un_catalogo_grande() -> None:
    class ArmGrande(Arm):
        async def search_catalog(
            self, *, tenant_id: str, query: str | None = None
        ) -> list[Producto]:
            return _muchos(1000)

    arm = ArmGrande()
    out = await turno(
        Claude(herramienta("ver_categoria", categoria="c3", pagina=2), texto("Tenemos varias.")),
        arm,
        "que tienen de c3",
    )
    assert out["reply_text"] == "Tenemos varias."


@pytest.mark.parametrize(
    "promesa",
    [
        "El total es Bs 43.00, sin costo de envío.",
        "Está agotado, pero cuando llegue le aviso.",
        "Lo tendremos listo a las 5.",
    ],
)
async def test_promesas_que_no_se_pueden_cumplir_se_reescriben(promesa: str) -> None:
    out = await turno(
        Claude(texto(promesa), texto("Le confirmo cuando una persona lo revise.")), Arm(), "y?"
    )
    assert out["reply_text"] == "Le confirmo cuando una persona lo revise."


async def test_la_busqueda_por_sentido_encuentra_lo_que_no_coincide_por_palabras() -> None:
    import asyncio

    class ArmPalabras(Arm):
        async def search_catalog(
            self, *, tenant_id: str, query: str | None = None
        ) -> list[Producto]:
            return PRODUCTOS if query is None else []

    class Vectores:
        async def embed(self, texto: str) -> list[float]:
            t = texto.lower()
            return [1.0, 0.0] if ("agua" in t or "llave" in t) else [0.0, 1.0]

    catalogo._indices.pop("sentido", None)
    arm, modelos = ArmPalabras(), Vectores()
    assert await catalogo.buscar(arm, modelos, "sentido", "cortar el agua") == []
    for _ in range(3):  # el índice se arma en segundo plano
        await asyncio.sleep(0)
    hallados = await catalogo.buscar(arm, modelos, "sentido", "cortar el agua")
    assert [p.id for p in hallados] == ["PL-001"]
