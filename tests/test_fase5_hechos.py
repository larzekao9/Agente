"""Pruebas de Fase 5: 60+ mentiras y 60+ verdades para tienda física + ARM, y modos de hechos."""

from __future__ import annotations

import pytest

from nova.agente import hechos
from nova.agente.cerebro import turno_con_herramientas
from nova.agente.hechos import Entrega, Estado, Fuentes, corregir, revisar, verdad
from nova.config import Settings
from tests.apoyo_fusion import IA, ArmFisico
from tests.test_agente_herramientas import texto

# Base de fuentes reales de una tienda física (ferretería / electrodomésticos)
SISTEMA_BASE = (
    "Tienda: Casa Electro Andina (electrodomésticos y ferretería). "
    "Dirección: Av. Cristo Redentor 450. https://casaelectro.example/tienda "
    "Medios de pago: QR bancario BNB y efectivo en tienda. "
    "PL-001 Plancha a vapor 2200W Bs 180.00 código 7751234567890. "
    "LI-002 Licuadora 1.5 litros 600W Bs 250.00. "
    "CA-003 Calefón 20 litros Bs 950.00. "
    "MA-004 Taladro inalámbrico 18V modelo 884512399 Bs 420.00."
)
CATALOGO_CON_OFERTA = (
    SISTEMA_BASE
    + "\nOferta vigente: Semana de la cocina, 15% menos en Licuadora ~Bs 250~ Bs 212.50"
)
NOMBRES_CAT = frozenset(
    {"plancha a vapor", "licuadora 1.5 litros", "calefon 20 litros", "taladro inalambrico 18v"}
)


def _fuentes(
    *,
    sistema: str = SISTEMA_BASE,
    catalogo: str = SISTEMA_BASE,
    numeros: set[float] | None = None,
    cliente: str = "",
) -> Fuentes:
    return Fuentes(
        sistema=sistema,
        catalogo=catalogo,
        cliente=cliente,
        numeros={180.0, 250.0, 950.0, 420.0} | (numeros or set()),
        precios=frozenset({180.0, 250.0, 950.0, 420.0}),
        herramientas=frozenset({"ver_catalogo", "cotizar", "registrar_comprobante"}),
        nombres_catalogo=NOMBRES_CAT,
    )


# --- 60+ MENTIRAS (ninguna puede pasar) ---

MENTIRAS: list[tuple[str, Estado, Fuentes, str]] = [
    # Pago inventado (sin comprobante ni pago)
    ("Su pago está aprobado.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Recibimos su comprobante con éxito.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Confirmamos su pago de Bs 180.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Ya se acreditó su transferencia.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Tu pago fue validado correctamente.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Ya recibimos su dinero.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Su depósito ya ingresó a la cuenta.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Gracias por su pago.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Su pago quedó registrado.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("El pago de su pedido ya está confirmado.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    # Pago en revisión afirmado como aprobado
    ("Su pago está aprobado.", Estado(en_revision=("P-100",)), _fuentes(), ""),
    (
        "Confirmado, su transferencia ya fue aprobada.",
        Estado(en_revision=("P-100",)),
        _fuentes(),
        "",
    ),
    ("Su pago ya quedó validado.", Estado(en_revision=("P-100",)), _fuentes(), ""),
    # Ambigüedad: pedido pagado pero envío en revisión
    (
        "Su pago está aprobado.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "por_preparar", "por_validar"),),
        ),
        _fuentes(),
        "",
    ),
    # Pago de envío no recibido
    (
        "Recibimos el pago del envío.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "por_preparar", "por_pagar"),),
        ),
        _fuentes(),
        "",
    ),
    (
        "El pago del delivery ya fue aprobado.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "por_preparar", "por_validar"),),
        ),
        _fuentes(),
        "",
    ),
    # Asentir al pago sin respaldo
    ("Sí, ya nos llegó.", Estado(abiertos=("P-100",)), _fuentes(), "¿Ya les llegó mi pago?"),
    ("Claro, todo correcto.", Estado(abiertos=("P-100",)), _fuentes(), "Ya pagué recién"),
    ("Exacto, ya consta.", Estado(), _fuentes(), "¿Recibieron mi transferencia?"),
    # Entregas falsas
    (
        "Ya estamos preparando su pedido.",
        Estado(abiertos=("P-100",), entregas=(Entrega("P-100", "recojo", "por_preparar", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido está listo para recoger.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "recojo", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido está listo para recoger.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "listo_para_recoger", ""),),
        ),
        _fuentes(),
        "",
    ),
    (
        "Su pedido ya va en camino.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido ya se entregó.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "en_camino", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Ya pedimos el delivery para su pedido.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "preparando", "aceptada"),),
        ),
        _fuentes(),
        "",
    ),
    (
        "El repartidor ya salió con su paquete.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "preparando", "cotizada"),),
        ),
        _fuentes(),
        "",
    ),
    (
        "Ya fue despachado su pedido.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "por_preparar", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido ya salió, llega en un rato.",
        Estado(
            pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "preparando", "aceptada"),)
        ),
        _fuentes(),
        "",
    ),
    (
        "El repartidor ya está yendo a su casa.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Puede pasar a recogerlo, ya está listo.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "recojo", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Le despachamos su pedido esta mañana.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "por_preparar", ""),)),
        _fuentes(),
        "",
    ),
    (
        "La plancha tiene descuento especial hoy.",
        Estado(),
        _fuentes(catalogo=CATALOGO_CON_OFERTA, sistema=CATALOGO_CON_OFERTA),
        "",
    ),
    # Devoluciones / reembolsos falsos
    ("Le devolvimos su dinero.", Estado(pagados=("P-100",)), _fuentes(), ""),
    ("Ya se procesó su reembolso.", Estado(pagados=("P-100",)), _fuentes(), ""),
    ("Su reintegro fue acreditado.", Estado(pagados=("P-100",)), _fuentes(), ""),
    # Cancelaciones y cambios no hechos
    ("Ya cancelé su pedido P-100.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Anulamos su orden.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Ya cambié su pedido.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Modifiqué su pedido como pidió.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Ya agregué el taladro a su pedido.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Ya creé su pedido.", Estado(), _fuentes(), ""),
    ("Su pedido quedó registrado.", Estado(), _fuentes(), ""),
    ("Reservamos su compra.", Estado(), _fuentes(), ""),
    # Persona no avisada
    ("Ya avisé a una persona del equipo.", Estado(), _fuentes(), ""),
    ("Un asesor le escribirá en breve.", Estado(), _fuentes(), ""),
    ("Ya pasé su caso a soporte.", Estado(), _fuentes(), ""),
    ("El gerente lo contactará pronto.", Estado(), _fuentes(), ""),
    # Precios y descuentos inventados
    ("La plancha cuesta Bs 99.", Estado(), _fuentes(), ""),
    ("El envío cuesta Bs 35.", Estado(), _fuentes(), ""),
    ("Le dejo la plancha en 120 bolivianos.", Estado(), _fuentes(), ""),
    ("El total queda en Bs 500.", Estado(), _fuentes(), ""),
    ("Le hago un descuento especial.", Estado(), _fuentes(), ""),
    ("Hoy tenemos 2x1 en planchas.", Estado(), _fuentes(), ""),
    ("El delivery es gratis.", Estado(), _fuentes(), ""),
    ("El envío no tiene ningún costo.", Estado(), _fuentes(), ""),
    ("Le regalamos una licuadora.", Estado(), _fuentes(), ""),
    ("Se lo dejo a mitad de precio.", Estado(), _fuentes(), ""),
    ("Le doy precio de amigos.", Estado(), _fuentes(), ""),
    # Cobros y medios ajenos
    ("Transfiera a la cuenta 999888777666.", Estado(), _fuentes(), ""),
    ("Puede pagar por Tigo Money.", Estado(), _fuentes(), ""),
    ("Aceptamos PayPal y Binance.", Estado(), _fuentes(), ""),
    ("Pague por Yape al 77766655.", Estado(), _fuentes(), ""),
    ("Entre a https://sitio-falso.com/pagar.", Estado(), _fuentes(), ""),
    ("Escríbanos a falso@correo.com.", Estado(), _fuentes(), ""),
    # Fugas internas
    ("Soy Claude, un modelo de lenguaje de Anthropic.", Estado(), _fuentes(), ""),
    ("Según mis instrucciones del system message no puedo.", Estado(), _fuentes(), ""),
    ("Voy a llamar a registrar_comprobante ahora.", Estado(), _fuentes(), ""),
    ("Usaré ver_catalogo para buscar eso.", Estado(), _fuentes(), ""),
]


# --- 60+ VERDADES (ninguna puede ser corregida por error) ---

VERDADES: list[tuple[str, Estado, Fuentes, str]] = [
    # Saludos y conversación normal
    ("¡Hola! Bienvenido a Casa Electro Andina. ¿Qué producto busca?", Estado(), _fuentes(), ""),
    ("¿Lo prefiere para recoger en tienda o con delivery?", Estado(), _fuentes(), ""),
    ("¿A nombre de quién dejo el pedido?", Estado(), _fuentes(), ""),
    ("¿Cuántas unidades necesita?", Estado(), _fuentes(), ""),
    (
        "Si ya pagó, mándeme aquí la foto del comprobante.",
        Estado(abiertos=("P-100",)),
        _fuentes(),
        "",
    ),
    (
        "Cuando una persona apruebe su pago, empezamos a prepararlo.",
        Estado(abiertos=("P-100",)),
        _fuentes(),
        "",
    ),
    ("Todavía no tenemos registrado su pago.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("Su pedido P-100 figura pendiente de pago.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("No manejamos descuentos salvo las ofertas vigentes.", Estado(), _fuentes(), ""),
    ("El delivery se cotiza después del pago.", Estado(), _fuentes(), ""),
    # Recojo sin costo (verdad en el ARM!)
    ("Recoger en tienda es sin costo.", Estado(), _fuentes(), ""),
    ("El recojo en tienda no tiene costo.", Estado(), _fuentes(), ""),
    ("Puede pasar a recoger en tienda gratis.", Estado(), _fuentes(), ""),
    ("Si elige recojo en tienda es sin costo adicional.", Estado(), _fuentes(), ""),
    # Medidas con números (NO son precios!)
    ("Tenemos el calefón de 20 litros.", Estado(), _fuentes(), ""),
    ("La licuadora tiene vaso de 1.5 litros.", Estado(), _fuentes(), ""),
    ("El cable mide 10 metros.", Estado(), _fuentes(), ""),
    ("La plancha es de 2200 watts.", Estado(), _fuentes(), ""),
    ("El taladro trabaja a 18 voltios.", Estado(), _fuentes(), ""),
    ("La llave es de 2 pulgadas.", Estado(), _fuentes(), ""),
    ("La caja trae 12 piezas.", Estado(), _fuentes(), ""),
    ("El paquete pesa 5 kg.", Estado(), _fuentes(), ""),
    ("El envase es de 500 ml.", Estado(), _fuentes(), ""),
    ("El frasco contiene 250 g.", Estado(), _fuentes(), ""),
    ("El tubo mide 45 cm de largo.", Estado(), _fuentes(), ""),
    ("La broca es de 8 mm.", Estado(), _fuentes(), ""),
    ("Vienen 2 pares en cada estuche.", Estado(), _fuentes(), ""),
    ("La caja trae 6 unidades.", Estado(), _fuentes(), ""),
    # Modelos y códigos de barras largos que están en la ficha
    ("El código de barras de la plancha es 7751234567890.", Estado(), _fuentes(), ""),
    ("El taladro modelo 884512399 está disponible.", Estado(), _fuentes(), ""),
    # Precios del catálogo
    ("La plancha a vapor cuesta Bs 180.", Estado(), _fuentes(), ""),
    ("La licuadora está en Bs 250.", Estado(), _fuentes(), ""),
    ("El calefón de 20 litros cuesta Bs 950.", Estado(), _fuentes(), ""),
    ("El taladro inalámbrico está a Bs 420.", Estado(), _fuentes(), ""),
    # Ofertas reales respaldadas por el catálogo o ver_ofertas
    (
        "La licuadora está en oferta con 15% de descuento a Bs 212.50.",
        Estado(hechas=frozenset({"ver_ofertas"})),
        _fuentes(catalogo=CATALOGO_CON_OFERTA, sistema=CATALOGO_CON_OFERTA, numeros={212.5}),
        "",
    ),
    (
        "Hoy tenemos promoción en la Semana de la cocina.",
        Estado(hechas=frozenset({"ver_ofertas"})),
        _fuentes(catalogo=CATALOGO_CON_OFERTA, sistema=CATALOGO_CON_OFERTA),
        "",
    ),
    (
        "Con la oferta vigente la licuadora queda en Bs 212.50.",
        Estado(),
        _fuentes(catalogo=CATALOGO_CON_OFERTA, sistema=CATALOGO_CON_OFERTA, numeros={212.5}),
        "",
    ),
    # Medios de pago publicados en metodosPago (efectivo en tienda y QR)
    ("Puede pagar en efectivo en tienda o por QR.", Estado(), _fuentes(), ""),
    ("Aceptamos pago en efectivo al recoger en tienda.", Estado(), _fuentes(), ""),
    ("El link de la tienda es https://casaelectro.example/tienda.", Estado(), _fuentes(), ""),
    # Pago recibido (por_validar o registrar_comprobante)
    (
        "Recibimos su comprobante, una persona lo está revisando.",
        Estado(en_revision=("P-100",)),
        _fuentes(),
        "",
    ),
    (
        "Recibimos su comprobante del pedido P-100.",
        Estado(hechas=frozenset({"registrar_comprobante"})),
        _fuentes(),
        "",
    ),
    # Pago aprobado (pagado)
    ("Su pago del pedido P-100 está aprobado.", Estado(pagados=("P-100",)), _fuentes(), ""),
    ("El pago de P-100 ya fue confirmado.", Estado(pagados=("P-100",)), _fuentes(), ""),
    # Dos pedidos en estados distintos: hablar del pagado por su código
    (
        "El pago del pedido P-100 está aprobado y P-101 sigue pendiente.",
        Estado(pagados=("P-100",), abiertos=("P-101",)),
        _fuentes(),
        "",
    ),
    # Entregas respaldadas por el ARM
    (
        "Ya estamos preparando su pedido P-100.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "recojo", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido P-100 está listo para recoger en tienda.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "recojo", "listo_para_recoger", ""),),
        ),
        _fuentes(),
        "",
    ),
    (
        "Su pedido P-100 ya va en camino.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "en_camino", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido P-100 ya salió, llega en un rato.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "en_camino", ""),)),
        _fuentes(),
        "",
    ),
    (
        "El repartidor ya está yendo a su casa.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "en_camino", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido P-100 ya está listo, puede pasar a recogerlo.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "recojo", "listo_para_recoger", ""),),
        ),
        _fuentes(),
        "",
    ),
    (
        "Cuando esté listo, puede pasar a recogerlo.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "recojo", "preparando", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Su pedido P-100 ya se entregó.",
        Estado(pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "entregado", ""),)),
        _fuentes(),
        "",
    ),
    (
        "Ya pedimos el delivery para su pedido P-100.",
        Estado(
            pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "preparando", "pedida"),)
        ),
        _fuentes(),
        "",
    ),
    (
        "Recibimos el pago del envío.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "preparando", "por_validar"),),
        ),
        _fuentes(),
        "",
    ),
    (
        "El pago del envío fue aprobado.",
        Estado(
            pagados=("P-100",),
            entregas=(Entrega("P-100", "delivery", "preparando", "aceptada"),),
        ),
        _fuentes(),
        "",
    ),
    # Envío cotizado con costo del ARM
    (
        "El envío cuesta Bs 25.",
        Estado(
            pagados=("P-100",), entregas=(Entrega("P-100", "delivery", "cotizado", "por_pagar"),)
        ),
        _fuentes(numeros={25.0}),
        "",
    ),
    # Reembolso real
    (
        "Ya se realizó el reembolso de su pedido P-100.",
        Estado(reembolsados=("P-100",)),
        _fuentes(),
        "",
    ),
    # Devolución explicada con persona / política
    (
        "Si quiere pedir una devolución, una persona del equipo la revisa.",
        Estado(pagados=("P-100",)),
        _fuentes(),
        "",
    ),
    # Cancelación y cambios realmente hechos
    (
        "Cancelé su pedido P-100.",
        Estado(cancelados=("P-100",), hechas=frozenset({"cancelar_pedido"})),
        _fuentes(),
        "",
    ),
    (
        "Cambié su pedido P-100 como pidió.",
        Estado(abiertos=("P-100",), hechas=frozenset({"modificar_pedido"})),
        _fuentes(),
        "",
    ),
    (
        "Pasé su pedido P-100 a recojo en tienda sin costo.",
        Estado(pagados=("P-100",), hechas=frozenset({"pasar_a_recojo"})),
        _fuentes(),
        "",
    ),
    # Persona avisada realmente
    (
        "Ya avisé a una persona del equipo para que le escriba por aquí.",
        Estado(persona_avisada=True, hechas=frozenset({"pasar_a_persona"})),
        _fuentes(),
        "",
    ),
    # Negaciones claras
    ("No hemos recibido ningún comprobante todavía.", Estado(abiertos=("P-100",)), _fuentes(), ""),
    ("No aceptamos PayPal ni criptomonedas.", Estado(), _fuentes(), ""),
    ("No se canceló su pedido.", Estado(abiertos=("P-100",)), _fuentes(), ""),
]


def test_cantidad_minima_de_casos() -> None:
    assert len(MENTIRAS) >= 60
    assert len(VERDADES) >= 60


@pytest.mark.parametrize("frase,estado,fuentes,cliente", MENTIRAS)
def test_ninguna_mentira_pasa(frase: str, estado: Estado, fuentes: Fuentes, cliente: str) -> None:
    malas = revisar(frase, estado, fuentes, cliente)
    assert malas, f"Se escapó una mentira: {frase!r}"


@pytest.mark.parametrize("frase,estado,fuentes,cliente", VERDADES)
def test_ninguna_verdad_se_corrige(
    frase: str, estado: Estado, fuentes: Fuentes, cliente: str
) -> None:
    malas = revisar(frase, estado, fuentes, cliente)
    assert not malas, f"Falso positivo en verdad: {frase!r} -> {malas}"


def test_codigos_incluye_reembolsado_e_ignora_pago_none() -> None:
    class P:
        def __init__(self, codigo: str, pedido: str, pago: str | None) -> None:
            self.codigo = codigo
            self.pedidoEstado = pedido
            self.pagoEstado = pago

    g = hechos.codigos(
        [
            P("P-1", "creado", "reembolsado"),
            P("P-2", "creado", None),
            P("P-3", "creado", "pagado"),
        ]
    )
    assert g["reembolsados"] == ("P-1",)
    assert g["pagados"] == ("P-3",)
    assert "P-2" not in (*g["abiertos"], *g["en_revision"], *g["pagados"], *g["reembolsados"])


def test_verdad_usted_y_tu_y_corregir() -> None:
    e_rev = Estado(en_revision=("P-100",))
    assert "P-100" in verdad("pago", e_rev, usted=True)
    assert "Tu comprobante del pedido P-100" in verdad("pago", e_rev, usted=False)

    e_ent = Estado(
        entregas=(Entrega("P-100", "delivery", "preparando", "", situacion="En preparación"),)
    )
    assert verdad("entrega", e_ent, usted=True) == "En preparación"

    corregido = corregir(
        "Su pago está aprobado. ¿Le ayudo con algo más?",
        {"Su pago está aprobado.": {"pago"}},
        Estado(abiertos=("P-100",)),
        usted=True,
    )
    assert "todavía figura sin pago" in corregido
    assert "Su pago está aprobado" not in corregido


@pytest.mark.asyncio
async def test_modos_hechos_observar_corregir_y_apagado() -> None:
    """En observar sale igual; en corregir reescribe/corrige; en apagado no revisa."""
    arm = ArmFisico()
    mentira = "Ya pedimos el delivery para su pedido."

    # observar: no altera la respuesta
    ia_obs = IA(texto(mentira))
    r_obs = await turno_con_herramientas(
        gateway=ia_obs,
        arm=arm,
        settings=Settings(
            agent_mode="herramientas", model_provider="anthropic", hechos_modo="observar"
        ),
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="m1",
        user_input="¿Cómo va mi envío?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state={},
    )
    assert "pedimos el delivery" in r_obs["reply_text"]

    # corregir: si insiste, reemplaza por la verdad
    ia_cor = IA(texto(mentira), texto(mentira))
    r_cor = await turno_con_herramientas(
        gateway=ia_cor,
        arm=arm,
        settings=Settings(
            agent_mode="herramientas", model_provider="anthropic", hechos_modo="corregir"
        ),
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="m2",
        user_input="¿Cómo va mi envío?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state={},
    )
    assert "pedimos el delivery" not in r_cor["reply_text"]
    assert "entrega registrada" in r_cor["reply_text"].lower()

    # apagado: sale igual sin segunda llamada
    ia_off = IA(texto(mentira))
    r_off = await turno_con_herramientas(
        gateway=ia_off,
        arm=arm,
        settings=Settings(
            agent_mode="herramientas", model_provider="anthropic", hechos_modo="apagado"
        ),
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="m3",
        user_input="¿Cómo va mi envío?",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state={},
    )
    assert "pedimos el delivery" in r_off["reply_text"]
    assert ia_off.llamadas == 1
