"""Controles del cerebro con herramientas: lo que el código no deja hacer a Claude."""

from types import SimpleNamespace
from typing import Any

import pytest

from nova.agente import puede_atender, turno_con_herramientas
from nova.agente.cerebro import RESPALDO
from nova.agente.herramientas import dijo_que_si
from nova.arm.client import ArmApiError, ArmUnavailableError
from nova.arm.schemas import (
    Concepto,
    Item2,
    OfertaPublica,
    Pedido,
    Producto,
    SalidaCancelarPedido,
    SalidaCotizarCarrito,
    SalidaCrearPedido,
    SalidaInformacionNegocio,
    SalidaModificarPedido,
    SalidaRegistrarComprobante,
    Validaciones,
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
        self.personas: list[dict[str, Any]] = []
        self.persona_falla = False
        self.pedidos: list[Pedido] = []
        self.catalogo: list[Producto] = list(PRODUCTOS)
        self.info: dict[str, Any] = {}
        self.modificados: list[dict[str, Any]] = []
        self.modificar_rechazo: ArmApiError | None = None
        self.comprobantes: list[dict[str, Any]] = []
        self.comprobante_error: Exception | None = None
        self.ofertas: list[OfertaPublica] = []
        self.cotizacion_custom: dict[str, Any] | None = None
        self.pedido_creado_custom: dict[str, Any] | None = None
        self.pagos_envio: list[dict[str, Any]] = []
        self.pago_envio_error: Exception | None = None
        self.recojos: list[dict[str, Any]] = []
        self.recojo_error: Exception | None = None
        self.datos_delivery: list[dict[str, Any]] = []
        self.delivery_error: Exception | None = None
        self.delivery_faltan: list[str] = []

    async def get_customer_order(self, **kw: Any) -> list[Pedido]:
        return self.pedidos

    async def request_human(self, **kw: Any) -> Any:
        if self.persona_falla:
            raise ArmUnavailableError("sin respuesta")
        self.personas.append(kw)

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        return self.catalogo

    async def search_offers(
        self,
        *,
        tenant_id: str,
        texto: str | None = None,
        producto_ids: list[str] | None = None,
    ) -> list[OfertaPublica]:
        return list(self.ofertas)

    async def quote_cart(self, *, tenant_id: str, items: Any, delivery_type: str) -> Any:
        if self.cotizacion_custom is not None:
            return SalidaCotizarCarrito.model_validate(self.cotizacion_custom)
        precios = {p.id: p.precio_bs for p in self.catalogo}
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

    async def modify_order(self, **kw: Any) -> SalidaModificarPedido:
        if self.modificar_rechazo:
            raise self.modificar_rechazo
        self.modificados.append(kw)
        return SalidaModificarPedido.model_validate(
            {
                "ok": True,
                "pedido": {
                    "codigo": kw["order_code"],
                    "tenantId": "t",
                    "estado": "creado",
                    "tipoEntrega": kw.get("delivery_type") or "recojo",
                    "zona": None,
                    "items": [
                        {
                            "productoId": "PL-001",
                            "nombre": "Llave de paso",
                            "cantidad": 3,
                            "precio_unitario_bs": 38,
                            "subtotal_bs": 114,
                        }
                    ],
                    "subtotal_bs": 114,
                    "envio_bs": 0,
                    "total_bs": 114,
                    "creado": "hoy",
                },
                "cambios": [
                    {"productoId": "PL-001", "nombre": "Llave de paso", "antes": 1, "despues": 3}
                ],
                "entrega": None,
            }
        )

    async def create_order(self, **kw: Any) -> SalidaCrearPedido:
        self.creados.append(kw)
        if self.pedido_creado_custom is not None:
            return SalidaCrearPedido.model_validate(self.pedido_creado_custom)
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

    async def register_receipt(self, **kw: Any) -> SalidaRegistrarComprobante:
        if self.comprobante_error is not None:
            raise self.comprobante_error
        self.comprobantes.append(kw)
        datos = kw.get("datos_leidos")
        return SalidaRegistrarComprobante(
            ok=True,
            comprobanteId=77,
            pedidoCodigo="P-0100",
            totalBs=43.0,
            montoLeidoBs=datos.montoBs if datos else None,
            validaciones=Validaciones(
                legible=datos is not None,
                monto_ok=True,
                destinatario_ok=True,
                operacion_nueva=True,
                fecha_ok=True,
            ),
            concepto=Concepto.pedido,
            estado="por_validar",
        )

    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio.model_validate(
            {
                "nombre": "Ferre",
                "rubro": "ferretería",
                "delivery": True,
                "direccion": "Calle 1",
                "ubicacionLink": "",
                "horarioTexto": "Lun-Vie 8:00-18:00",
                "recojoDireccion": "",
                "recojoHorario": "",
                "metodosPago": [],
                "qr": None,
                **self.info,
            }
        )


def _uso() -> SimpleNamespace:
    return SimpleNamespace(input_tokens=10, output_tokens=5)


# El pedido va a nombre de alguien que el cliente dijo: en las pruebas está en su memoria.
NOMBRE_PRUEBA = "Cliente Prueba"
MEMORIA_PRUEBA = f"- nombre_cliente: {NOMBRE_PRUEBA}"


def herramienta(nombre: str, /, **entrada: Any) -> SimpleNamespace:
    if nombre == "armar_pedido":
        entrada.setdefault("nombre", NOMBRE_PRUEBA)
    bloque = SimpleNamespace(type="tool_use", name=nombre, input=entrada, id=f"id-{nombre}")
    return SimpleNamespace(stop_reason="tool_use", content=[bloque], usage=_uso())


def juntas(*respuestas: SimpleNamespace) -> SimpleNamespace:
    """Varias herramientas pedidas en la misma vuelta."""
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[b for r in respuestas for b in r.content],
        usage=_uso(),
    )


def texto(t: str) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text=t)], usage=_uso()
    )


class Claude:
    """Responde con el guion dado, una respuesta por vuelta."""

    def __init__(self, *guion: SimpleNamespace) -> None:
        self.guion = list(guion)
        self.vueltas = 0

    async def tool_turn(self, **kw: Any) -> SimpleNamespace:
        self.vueltas += 1
        self.mensajes = kw.get("messages", [])
        self.sistema = "\n".join(b.get("text", "") for b in kw.get("system", []))
        return self.guion.pop(0)

    def resultados_de_herramientas(self) -> str:
        """Lo que las herramientas le devolvieron a Claude en este turno."""
        bloques = [
            b
            for m in getattr(self, "mensajes", [])
            if isinstance(m["content"], list)
            for b in m["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        return "\n".join(str(b["content"]) for b in bloques)


AJUSTES = Settings(agent_mode="herramientas", model_provider="anthropic")
ITEMS = [{"producto_id": "PL-001", "cantidad": 1}, {"producto_id": "PL-005", "cantidad": 1}]


async def turno(
    claude: Claude,
    arm: Arm,
    texto_cliente: str,
    estado: Any = None,
    transcript: list[dict[str, str]] | None = None,
    *,
    foto: bytes | None = None,
    extractor: Any = None,
    texto_pago: bool = False,
) -> dict[str, Any]:
    return await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m1",
        user_input=texto_cliente,
        transcript=transcript or [],
        related_past=[],
        customer_context=MEMORIA_PRUEBA,
        topic_state=estado,
        foto=foto,
        extractor=extractor,
        texto_pago=texto_pago,
    )


def test_solo_atiende_texto_con_claude_y_el_interruptor() -> None:
    assert puede_atender(AJUSTES, has_image=False, degradation_mode="normal")
    assert puede_atender(AJUSTES, has_image=True, degradation_mode="normal")
    assert puede_atender(AJUSTES, has_image=False, degradation_mode="read_only")
    assert not puede_atender(AJUSTES, has_image=False, degradation_mode="off")
    assert not puede_atender(AJUSTES, has_image=False, degradation_mode="human_only")
    assert not puede_atender(AJUSTES, has_image=False, degradation_mode="no_llm")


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
        juntas(
            herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
            herramienta("confirmar_pedido"),
        ),
        texto("Listo, ¿lo confirma?"),
    )
    out = await turno(claude, arm, "si, dame la llave y el teflón para recoger")
    assert arm.creados == []
    assert "*Total: Bs 43,00*" in out["reply_text"]
    assert out["pending_cart"]["resumen_mostrado"] is True
    assert out["commerce_action"] == ""


async def test_armar_pedido_solo_no_gasta_otra_llamada_al_modelo() -> None:
    claude = Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"))
    out = await turno(claude, Arm(), "la llave y el teflón, recojo")
    assert claude.vueltas == 1
    assert out["reply_text"].startswith("Perfecto, esto es lo que armé:")
    assert "*Total: Bs 43,00*" in out["reply_text"]
    assert out["pending_cart"]["resumen_mostrado"] is True


async def test_armar_pedido_con_otra_herramienta_si_deja_responder_al_modelo() -> None:
    claude = Claude(
        juntas(
            herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
            herramienta("datos_de_pago"),
        ),
        texto("Le paso los datos de pago cuando confirme."),
    )
    await turno(claude, Arm(), "armame el pedido y dime cómo pago")
    assert claude.vueltas == 2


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


async def test_el_codigo_del_pedido_siempre_llega_al_cliente() -> None:
    arm = Arm()
    primero = await turno(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo")),
        arm,
        "la llave y el teflón, recojo",
    )
    out = await turno(
        Claude(herramienta("confirmar_pedido"), texto("Listo, ya puede pagar por transferencia.")),
        arm,
        "sí",
        {"pending_cart": primero["pending_cart"]},
    )
    assert "*Pedido P-0100 registrado*" in out["reply_text"]


async def test_no_dice_que_modelo_es() -> None:
    out = await turno(
        Claude(texto("Soy Claude Sonnet, de Anthropic."), texto("Soy el asistente de la tienda.")),
        Arm(),
        "que modelo eres?",
    )
    assert out["reply_text"] == "Soy el asistente de la tienda."


async def test_la_pregunta_de_cancelar_no_se_repite() -> None:
    out = await turno(
        Claude(
            herramienta("cancelar_pedido", codigo="P-0100"),
            texto("Aún no está pagado. ¿Confirma que quiere cancelar el pedido P-0100?"),
        ),
        Arm(),
        "cancela el P-0100",
    )
    assert out["reply_text"].lower().count("confirma que quiere cancelar") == 1


async def test_pedir_una_persona_la_avisa_sin_depender_del_modelo() -> None:
    arm = Arm()
    claude = Claude()  # sin guion: si el modelo se llamara, fallaría
    out = await turno(claude, arm, "quiero hablar con una persona")
    assert claude.vueltas == 0
    assert len(arm.personas) == 1 and "una persona" in arm.personas[0]["resumen"]
    assert out["handoff_requested"] is True
    assert "persona del equipo" in out["reply_text"]


async def test_si_el_sistema_no_responde_no_promete_que_avisó() -> None:
    arm = Arm()
    arm.persona_falla = True
    out = await turno(
        Claude(texto("No pude avisar ahora, ¿lo intento de nuevo?")), arm, "pasame con un asesor"
    )
    assert out["handoff_requested"] is False
    assert "ya le avisé" not in out["reply_text"]


async def test_nombrar_personas_en_un_pedido_no_pasa_a_nadie() -> None:
    arm = Arm()
    claude = Claude(texto("¿Para qué medida?"))
    await turno(claude, arm, "quiero 2 candados para una persona")
    assert arm.personas == [] and claude.vueltas == 1


async def test_un_resumen_con_total_sin_armar_el_pedido_se_reescribe_con_la_herramienta() -> None:
    claude = Claude(
        texto("Le dejo armado: llave y teflón, Total: 43.00 Bs. ¿Lo confirmo así?"),
        herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
    )
    out = await turno(claude, Arm(), "la llave y el teflón, recojo, ¿son 43 Bs?")
    assert claude.vueltas == 2
    assert "armar_pedido" in out["arm_calls"]
    assert out["pending_cart"] is not None and out["pending_cart"]["resumen_mostrado"] is True
    assert "*Total: Bs 43,00*" in out["reply_text"]


async def test_repetir_la_pregunta_con_un_pedido_ya_armado_no_se_reescribe() -> None:
    arm = Arm()
    primero = await turno(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo")),
        arm,
        "la llave y el teflón, recojo",
    )
    claude = Claude(texto("Seguimos con su pedido de 43 Bs. ¿Lo confirma?"))
    out = await turno(
        claude, arm, "no cancela, ¿eran 43 Bs?", {"pending_cart": primero["pending_cart"]}
    )
    assert claude.vueltas == 1
    assert "¿Lo confirma?" in out["reply_text"]


async def test_la_pregunta_de_cancelar_con_monto_no_se_toma_por_resumen() -> None:
    claude = Claude(
        herramienta("cancelar_pedido", codigo="P-0100"),
        texto(
            "¿Confirma que quiere cancelar el pedido P-0100 (2 candados, Bs 150)? Responda sí o no."
        ),
    )
    out = await turno(claude, Arm(), "cancela el P-0100, eran 2 candados de 150 Bs")
    assert claude.vueltas == 2
    assert "cancelar el pedido P-0100" in out["reply_text"]


async def test_modificar_pedido_se_aplica_con_las_cifras_del_arm() -> None:
    arm = Arm()
    claude = Claude(
        herramienta(
            "modificar_pedido",
            codigo="p-0100",
            cantidades=[{"producto_id": "pl-001", "cantidad": 3}],
        ),
        texto("Listo: ahora son 3 llaves de paso y el total es Bs 114.00."),
    )
    out = await turno(claude, arm, "mejor que sean 3 llaves en mi pedido P-0100")
    assert arm.modificados[0]["order_code"] == "P-0100"
    assert arm.modificados[0]["set_quantities"] == [("PL-001", 3)]
    assert "modificar_pedido" in out["arm_calls"]
    assert "Bs 114.00" in out["reply_text"]
    assert out["used_fallback"] is False


async def test_modificar_pedido_pagado_no_se_toca_y_se_manda_a_una_persona() -> None:
    arm = Arm()
    arm.modificar_rechazo = ArmApiError(
        status_code=409,
        codigo="ya_pagado",
        message="El pedido ya está pagado.",
        detalles={"requierePersona": True},
    )
    claude = Claude(
        herramienta("modificar_pedido", codigo="P-0100", agregar=ITEMS[:1]),
        texto("Ese pedido ya está pagado; le aviso a una persona del equipo."),
    )
    await turno(claude, arm, "agrégale otra llave al P-0100")
    assert arm.modificados == []
    vio = claude.resultados_de_herramientas()
    assert "ya_pagado" in vio and "pasar_a_persona" in vio


async def test_modificar_pedido_sin_cambios_ni_codigo_no_llama_al_arm() -> None:
    arm = Arm()
    claude = Claude(
        herramienta("modificar_pedido", codigo="P-0100"),
        texto("¿Qué quiere cambiar del pedido?"),
    )
    await turno(claude, arm, "quiero cambiar mi pedido")
    assert arm.modificados == []
    assert "ningún cambio" in claude.resultados_de_herramientas()


async def test_un_cambio_de_pedido_con_total_no_se_toma_por_resumen_sin_armar() -> None:
    claude = Claude(
        herramienta(
            "modificar_pedido", codigo="P-0100", entrega="delivery", direccion="Av. Banzer 123"
        ),
        texto("Hecho: su pedido pasó a delivery, total Bs 114.00. ¿Algo más?"),
    )
    out = await turno(claude, Arm(), "pásalo a delivery, vivo en Av. Banzer 123")
    assert claude.vueltas == 2
    assert "pasó a delivery" in out["reply_text"]


def _pedido_sin_pagar(pago: str = "pendiente", codigo: str = "P-0028") -> Pedido:
    return Pedido.model_validate(
        {
            "codigo": codigo,
            "estado": "creado",
            "pedidoEstado": "creado",
            "pagoEstado": pago,
            "situacion": "x",
            "tipoEntrega": "recojo",
            "zona": None,
            "entrega": "por_preparar",
            "items": [
                {
                    "productoId": "PL-001",
                    "nombre": "Llave de paso",
                    "cantidad": 1,
                    "precio_unitario_bs": 38,
                    "subtotal_bs": 38,
                }
            ],
            "subtotal_bs": 38,
            "total_bs": 38,
        }
    )


async def test_no_arma_el_pedido_si_el_cliente_no_dijo_como_lo_recibe() -> None:
    claude = Claude(
        herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
        texto("¿Lo recoge en tienda o prefiere delivery?"),
    )
    out = await turno(claude, Arm(), "quiero la llave y el teflón")
    assert out["pending_cart"] is None
    assert "no lo supongas" in claude.resultados_de_herramientas()
    assert "recoge" in out["reply_text"]


async def test_lo_que_el_cliente_dijo_antes_sobre_la_entrega_vale() -> None:
    claude = Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"))
    out = await turno(
        claude,
        Arm(),
        "la llave y el teflón",
        transcript=[
            {"role": "user", "content": "quiero ir a recogerlo"},
            {"role": "assistant", "content": "¿Qué necesita?"},
        ],
    )
    assert out["pending_cart"] is not None


async def test_no_repite_en_un_pedido_nuevo_lo_que_ya_esta_en_uno_sin_pagar() -> None:
    arm = Arm()
    arm.pedidos = [_pedido_sin_pagar()]
    claude = Claude(
        herramienta("armar_pedido", items=ITEMS, entrega="recojo"),
        texto("¿Lo sumo a su pedido P-0028 o prefiere uno aparte?"),
    )
    out = await turno(claude, arm, "ahora quiero también el teflón, recojo")
    assert out["pending_cart"] is None
    vio = claude.resultados_de_herramientas()
    assert "P-0028" in vio and "modificar_pedido" in vio
    assert "P-0028: 1 × Llave de paso" in claude.sistema


async def test_si_el_cliente_pide_un_pedido_aparte_se_arma() -> None:
    arm = Arm()
    arm.pedidos = [_pedido_sin_pagar()]
    claude = Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"))
    out = await turno(claude, arm, "mejor un pedido aparte con la llave y el teflón, recojo")
    assert out["pending_cart"] is not None


async def test_un_pedido_ya_pagado_no_cuenta_como_abierto() -> None:
    arm = Arm()
    arm.pedidos = [_pedido_sin_pagar(pago="pagado")]
    claude = Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo"))
    out = await turno(claude, arm, "la llave y el teflón, recojo")
    assert out["pending_cart"] is not None
    assert "P-0028" not in claude.sistema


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
    # «¿y?» llega a mitad de una charla: la presentación de la tienda no aplica.
    charla = [{"role": "user", "content": "hola"}, {"role": "assistant", "content": "¿Qué busca?"}]
    out = await turno(
        Claude(texto(promesa), texto("Le confirmo cuando una persona lo revise.")),
        Arm(),
        "y?",
        transcript=charla,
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


@pytest.mark.parametrize("activada", [False, True])
async def test_sin_memoria_vectorial_la_busqueda_no_llama_a_ollama(
    monkeypatch: pytest.MonkeyPatch, activada: bool
) -> None:
    import asyncio

    pedidos: list[str] = []

    class ClaudeConVectores(Claude):
        async def embed(self, texto: str) -> list[float]:
            pedidos.append(texto)
            return [1.0, 0.0]

    monkeypatch.setattr(catalogo, "_indices", {})
    monkeypatch.setattr(catalogo, "_armando", set())
    monkeypatch.setattr(AJUSTES, "memoria_vectorial", activada)
    claude = ClaudeConVectores(
        herramienta("buscar_productos", consulta="cortar el agua"), texto("¿Cuál le sirve?")
    )
    await turno(claude, Arm(), "algo para cortar el agua")
    for _ in range(5):  # el índice se arma en segundo plano
        await asyncio.sleep(0)
    assert bool(pedidos) is activada


# --- Montos con separador de miles -----------------------------------------------------------

from nova.execution.output_verifier import extract_monetary_amounts, numbers_in  # noqa: E402


@pytest.mark.parametrize(
    "escrito",
    ["Bs 1.450,00", "Bs 1,450.00", "Bs 1.450", "1450.00 Bs", "Bs 1450"],
)
def test_entiende_montos_con_separador_de_miles(escrito: str) -> None:
    assert extract_monetary_amounts(escrito) == ["1450.00"]
    assert 1450.0 in numbers_in(escrito)


def test_los_montos_chicos_siguen_igual() -> None:
    assert extract_monetary_amounts("Bs 75.00 y 5,50 Bs") == ["75.00", "5.50"]


# --- Vistas: lo que ve el cliente lo dibuja el código con datos del ARM ------------------------

from nova.agente import vistas  # noqa: E402
from nova.execution.choices import interactive_payload  # noqa: E402

TIENDA = "https://tienda.ejemplo.test/tienda/ferre"


def _con_web(p: Producto, *, foto: bool = False) -> Producto:
    return p.model_copy(
        update={
            "enlace": f"{TIENDA}/p/{p.id}",
            "enlaceCategoria": f"{TIENDA}/c/{p.categoria}",
            "foto": f"{TIENDA}/foto/{p.id}.png" if foto else None,
        }
    )


def _arm_con_tienda(*, foto: bool = False) -> Arm:
    arm = Arm()
    arm.catalogo = [_con_web(p, foto=foto) for p in PRODUCTOS]
    arm.info = {"enlaceTienda": TIENDA}
    return arm


def test_precios_con_formato_boliviano() -> None:
    assert vistas.bs(1450) == "Bs 1.450,00"
    assert vistas.bs(5) == "Bs 5,00"
    assert vistas.bs(1234567.5) == "Bs 1.234.567,50"


def test_el_enlace_depende_de_lo_que_se_muestra() -> None:
    uno, otro = (_con_web(p) for p in PRODUCTOS)
    assert vistas.enlace_para([uno], TIENDA) == f"{TIENDA}/p/PL-001"
    assert vistas.enlace_para([uno, otro], TIENDA) == f"{TIENDA}/c/plomería"
    ajeno = otro.model_copy(update={"enlaceCategoria": f"{TIENDA}/c/pinturas"})
    assert vistas.enlace_para([uno, ajeno], TIENDA) == TIENDA


def test_el_enlace_de_un_producto_va_siempre_y_la_portada_no_se_repite() -> None:
    uno = _con_web(PRODUCTOS[0])
    ficha = f"{TIENDA}/p/PL-001"
    assert ficha in vistas.mostrar([uno], enlace_tienda=TIENDA, ya_enviados={ficha})
    sin_categoria = [p.model_copy(update={"enlaceCategoria": None}) for p in (uno, uno)]
    assert TIENDA in vistas.mostrar(sin_categoria, enlace_tienda=TIENDA, ya_enviados=set())
    repetida = vistas.mostrar(sin_categoria, enlace_tienda=TIENDA, ya_enviados={TIENDA})
    assert "http" not in repetida


def test_la_lista_de_productos_se_puede_tocar_y_el_resumen_lleva_botones() -> None:
    lista = vistas.lista_productos([_con_web(p) for p in PRODUCTOS], enlace=None)
    modo, datos = interactive_payload(f"Tenemos esto:\n\n{lista}\n\n¿Cuál le sirve?") or ("", {})
    assert modo == "list"
    assert all("*" not in fila["title"] for fila in datos["sections"][0]["rows"])
    resumen = vistas.resumen_carrito(
        [{"nombre": "Llave", "cantidad": 2, "precio": 38}], "recojo", 76, False
    )
    assert "Bs 38,00 c/u → Bs 76,00" in resumen
    assert interactive_payload(resumen)[0] == "buttons"  # type: ignore[index]


async def test_mostrar_productos_pone_la_lista_entre_la_entrada_y_la_pregunta() -> None:
    claude = Claude(
        herramienta("mostrar_productos", ids=["pl-001", "PL-005"]),
        texto("Para esa fuga le sirven estos:\n\n¿Cuál prefiere?"),
    )
    out = await turno(claude, _arm_con_tienda(), "se me gotea la llave, qué tienen?")
    respuesta = out["reply_text"]
    assert respuesta.startswith("Para esa fuga le sirven estos:")
    assert '1. *Llave de paso 1/2"*: Bs 38,00' in respuesta
    assert f"Véalos con fotos en nuestra tienda: {TIENDA}/c/plomería" in respuesta
    assert respuesta.endswith("¿Cuál prefiere?")


async def test_un_solo_producto_va_con_su_foto_y_su_ficha() -> None:
    claude = Claude(
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("Esta es la que tenemos:\n\n¿Cuántas necesita?"),
    )
    out = await turno(claude, _arm_con_tienda(foto=True), "tienen llave de paso?")
    assert out["outbound_image"] == {"image_url": f"{TIENDA}/foto/PL-001.png"}
    assert f"Fotos y detalles: {TIENDA}/p/PL-001" in out["reply_text"]


async def test_no_muestra_productos_que_no_existen() -> None:
    claude = Claude(
        herramienta("mostrar_productos", ids=["XX-999"]),
        texto("Ese no lo tenemos, ¿busca algo parecido?"),
    )
    out = await turno(claude, _arm_con_tienda(), "tienen el XX-999?")
    assert "No existen: XX-999" in claude.resultados_de_herramientas()
    assert out["reply_text"] == "Ese no lo tenemos, ¿busca algo parecido?"


async def test_un_enlace_escrito_por_el_modelo_se_reescribe() -> None:
    claude = Claude(
        texto("Mire aquí: https://otra-tienda.test/ofertas"),
        texto("Se lo muestro con gusto, ¿qué producto busca?"),
    )
    out = await turno(claude, _arm_con_tienda(), "tienen página web?")
    assert out["reply_text"] == "Se lo muestro con gusto, ¿qué producto busca?"


async def test_desde_la_tienda_web_muestra_el_producto_y_pregunta_lo_que_falta() -> None:
    claude = Claude(
        texto("¡Buena elección! ¿Cuántas necesita y lo recoge en tienda o con delivery?")
    )
    out = await turno(claude, _arm_con_tienda(), "Quiero el producto PL-001")
    assert '*Llave de paso 1/2"*' in out["reply_text"]
    assert "viene de la tienda web" in claude.sistema
    assert out["reply_text"].endswith("¿Cuántas necesita y lo recoge en tienda o con delivery?")


async def test_las_categorias_se_muestran_con_el_enlace_de_la_tienda() -> None:
    claude = Claude(
        herramienta("mostrar_categorias"),
        texto("Esto es lo que vendemos:\n\n¿Qué le interesa?"),
    )
    out = await turno(claude, _arm_con_tienda(), "que venden?")
    assert "1. *Plomería*: 2 productos" in out["reply_text"]
    assert f"Vea todo con fotos en nuestra tienda: {TIENDA}" in out["reply_text"]


async def test_al_confirmar_muestra_el_pedido_y_como_pagar_con_el_qr() -> None:
    arm = _arm_con_tienda()
    arm.info["metodosPago"] = [
        {"tipo": "qr", "nombre": "Pago con QR", "detalle": "QR a nombre de Ferre (prueba)"}
    ]
    arm.info["qr"] = {"mime": "image/png", "base64": "QUJD", "vigenteHasta": "2027-12-21"}
    primero = await turno(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo")),
        arm,
        "la llave y el teflón, recojo",
    )
    out = await turno(
        Claude(herramienta("confirmar_pedido"), texto("¡Listo, gracias por su compra!")),
        arm,
        "sí",
        {"pending_cart": primero["pending_cart"]},
    )
    respuesta = out["reply_text"]
    assert respuesta.startswith("¡Listo, gracias por su compra!")
    assert "✅ *Pedido P-0100 registrado*" in respuesta and "💳 *Cómo pagar*" in respuesta
    assert "Le envío el QR en esta imagen." in respuesta
    assert out["outbound_image"] == {"image_base64": "QUJD", "mime_type": "image/png"}


async def test_el_verbo_llamar_no_se_toma_por_el_nombre_de_un_modelo() -> None:
    claude = Claude(texto("Estas son las categorías. ¿Qué le llama la atención?"))
    out = await turno(claude, Arm(), "que venden?")
    assert out["reply_text"] == "Estas son las categorías. ¿Qué le llama la atención?"


async def test_como_pagar_no_se_repite_y_la_cuenta_del_negocio_no_se_tapa() -> None:
    arm = _arm_con_tienda()
    arm.info["metodosPago"] = [
        {"tipo": "qr", "nombre": "Pago con QR", "detalle": "Cuenta N.º 000-0000000-0-00"}
    ]
    claude = Claude(
        herramienta("datos_de_pago"),
        texto(
            "Estas son las formas de pago:\n\n- Pago con QR a la cuenta 000-0000000-0-00"
            "\n\n¿Algo más?"
        ),
    )
    out = await turno(claude, arm, "como pago?")
    respuesta = out["reply_text"]
    assert respuesta.count("000-0000000-0-00") == 1
    assert respuesta.startswith("Estas son las formas de pago:") and respuesta.endswith(
        "¿Algo más?"
    )


async def test_si_el_modelo_escribe_el_producto_a_mano_se_rehace_con_su_ficha() -> None:
    claude = Claude(
        texto('¡Sí! *Llave de paso 1/2"* a Bs 38,00. ¿Le interesa?'),
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("¡Sí, tenemos! ¿Le interesa?"),
    )
    out = await turno(claude, _arm_con_tienda(foto=True), "tienen llave de paso?")
    assert "mostrar_productos" in out["arm_calls"]
    assert out["outbound_image"] == {"image_url": f"{TIENDA}/foto/PL-001.png"}
    assert f"Fotos y detalles: {TIENDA}/p/PL-001" in out["reply_text"]


async def test_un_parrafo_con_pregunta_queda_entrada_ficha_y_pregunta() -> None:
    claude = Claude(
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("¡Sí! Esta es la que tenemos. ¿Quiere que se la arme en un pedido? 😊"),
    )
    out = await turno(claude, _arm_con_tienda(), "tienen llave de paso?")
    respuesta = out["reply_text"]
    assert respuesta.startswith("¡Sí! Esta es la que tenemos.")
    assert respuesta.endswith("¿Quiere que se la arme en un pedido? 😊")
    assert respuesta.index('*Llave de paso 1/2"*') < respuesta.index("¿Quiere")


# --- A nombre de quién va el pedido ---


async def _turno_sin_memoria(claude: Claude, arm: Arm, texto_cliente: str) -> dict[str, Any]:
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
        topic_state=None,
    )


async def test_sin_nombre_no_se_arma_el_pedido_y_se_pregunta() -> None:
    claude = Claude(
        herramienta("armar_pedido", items=ITEMS, entrega="recojo", nombre=""),
        texto("¿A nombre de quién dejo el pedido?"),
    )
    out = await _turno_sin_memoria(claude, Arm(), "la llave y el teflón, recojo")
    assert "Falta a nombre de quién" in claude.resultados_de_herramientas()
    assert not out.get("pending_cart")


async def test_un_nombre_inventado_no_vale() -> None:
    claude = Claude(
        herramienta("armar_pedido", items=ITEMS, entrega="recojo", nombre="Juan Pérez"),
        texto("¿A nombre de quién dejo el pedido?"),
    )
    out = await _turno_sin_memoria(claude, Arm(), "la llave y el teflón, recojo")
    assert "Falta a nombre de quién" in claude.resultados_de_herramientas()
    assert "Juan" not in out["reply_text"]


async def test_el_nombre_que_dio_el_cliente_va_al_resumen_al_arm_y_a_la_memoria() -> None:
    arm = Arm()
    primero = await _turno_sin_memoria(
        Claude(herramienta("armar_pedido", items=ITEMS, entrega="recojo", nombre="luis angel")),
        arm,
        "la llave y el teflón, recojo, a nombre de Luis Angel",
    )
    assert "A nombre de: *Luis Angel*" in primero["reply_text"]
    out = await turno(
        Claude(herramienta("confirmar_pedido"), texto("¡Listo!")),
        arm,
        "sí",
        {"pending_cart": primero["pending_cart"]},
    )
    assert arm.creados[-1]["nombre_cliente"] == "Luis Angel"
    assert out["memory_note"]["nombre_cliente"] == "Luis Angel"


# --- Presentarse como la tienda en el primer mensaje ---


async def test_al_primer_saludo_se_presenta_la_tienda() -> None:
    claude = Claude(texto("Buenas noches. ¿Qué necesita?"))
    out = await _turno_sin_memoria(claude, Arm(), "Pack")
    assert out["reply_text"] == "¡Hola! Bienvenido a *Ferre*, tienda de ferretería. ¿Qué necesita?"


async def test_si_el_modelo_ya_se_presento_no_se_repite() -> None:
    claude = Claude(texto("¡Hola! Bienvenido a Ferre, ¿en qué le ayudo?"))
    out = await _turno_sin_memoria(claude, Arm(), "hola")
    assert out["reply_text"].count("Ferre") == 1


async def test_en_una_charla_ya_empezada_no_se_presenta_de_nuevo() -> None:
    claude = Claude(texto("¿Qué necesita?"))
    out = await turno(
        claude, Arm(), "hola", transcript=[{"role": "user", "content": "hola"},
                                           {"role": "assistant", "content": "Bienvenido."}]
    )  # fmt: skip
    assert "Ferre" not in out["reply_text"]


@pytest.mark.parametrize(
    ("texto", "promete"),
    [
        ("*Entrega y delivery*: puede recoger en tienda sin costo. El delivery se cotiza.", False),
        ("Si lo recoge en tienda, no tiene costo de envío.", False),
        ("El delivery es gratis.", True),
        ("Puede recogerlo en tienda. El envío no tiene costo.", True),
    ],
)
def test_recoger_en_tienda_sin_costo_no_es_prometer_envio_gratis(texto: str, promete: bool) -> None:
    from nova.agente.cerebro import _plano, _promete_envio_gratis

    assert _promete_envio_gratis(_plano(texto)) is promete


async def test_fuera_de_tema_se_marca_y_el_insulto_pesa_doble() -> None:
    broma = await turno(
        Claude(herramienta("fuera_de_tema", tipo="burla"), texto("Vendemos electrodomésticos.")),
        Arm(),
        "jajaja bot tonto",
    )
    assert broma["fuera_de_tema"] == 1
    insulto = await turno(
        Claude(herramienta("fuera_de_tema", tipo="insulto_o_acoso"), texto("¿Le ayudo?")),
        Arm(),
        "eres un inútil",
    )
    assert insulto["fuera_de_tema"] == 2
    normal = await turno(Claude(texto("¿Qué llave busca?")), Arm(), "precio de la llave")
    assert normal["fuera_de_tema"] == 0


async def test_no_repite_la_misma_respuesta_seguida() -> None:
    charla = [
        {"role": "user", "content": "xd"},
        {"role": "assistant", "content": "¿En qué le ayudo con algo de la tienda?"},
    ]
    out = await turno(
        Claude(
            texto("¿En qué le ayudo con algo de la tienda?"),
            texto("Tenemos ofertas en cocina, ¿le muestro?"),
        ),
        Arm(),
        "xd",
        transcript=charla,
    )
    assert out["reply_text"] == "Tenemos ofertas en cocina, ¿le muestro?"


async def test_responde_siempre_en_espanol() -> None:
    out = await turno(
        Claude(
            texto("I'm the assistant for the store. How can I help you with our products?"),
            texto("Soy el asistente de la tienda. ¿En qué le ayudo?"),
        ),
        Arm(),
        "Can you talk in English?",
        transcript=[{"role": "user", "content": "hola"}, {"role": "assistant", "content": "Hola"}],
    )
    assert out["reply_text"] == "Soy el asistente de la tienda. ¿En qué le ayudo?"


async def test_no_pide_el_codigo_sin_revisar_sus_pedidos() -> None:
    out = await turno(
        Claude(
            texto("Para el reembolso necesito el código de su pedido."),
            herramienta("mis_pedidos"),
            texto("No veo pedidos en este número. ¿Compró con otro número?"),
        ),
        Arm(),
        "quiero un reembolso",
        transcript=[{"role": "user", "content": "hola"}, {"role": "assistant", "content": "Hola"}],
    )
    assert out["reply_text"].startswith("No veo pedidos") and not out["used_fallback"]
