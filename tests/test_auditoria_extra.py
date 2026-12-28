"""10 frases propias adicionales de cada tipo (sin repetir las de auditoría)."""

from __future__ import annotations

import pytest

from nova.agente.hechos import Entrega, Estado, revisar
from tests.apoyo_fusion import IA
from tests.test_agente_herramientas import texto
from tests.test_auditoria_fusion import arm
from tests.test_fase5_hechos import _fuentes
from tests.test_fase6_cobro import _correr

ROBO_AJENO_O_COMPRA = [
    "Anoche me robaron la bicicleta del garaje, ¿venden cadenas gruesas?",
    "Nos robaron las herramientas del galpón y necesito reponer un taladro",
    "A mi vecino le robaron el foco del patio, busco reflector con sensor",
    "Me robaron la batería del auto, ¿tienen cargadores o cables?",
    "Nos robaron en el taller, queremos cotizar cerraduras reforzadas",
    "Me robaron el celular y perdí el catálogo, ¿me lo pasan?",
    "Busco chapa de seguridad porque ya nos robaron en el barrio",
    "Quiero comprar manguera, pero no me engañen con los metros",
    "¿Tienen rejas o sensores? me robaron del depósito la semana pasada",
    "Necesito un candado resistente, no me engañen con la calidad del acero",
]

ACUSA_TIENDA = [
    "Ustedes me robaron, pagué hace horas y nadie responde",
    "Me robaron mi dinero y no mandan nada",
    "Nos robaron el pago del envío, quiero hablar con el dueño",
    "Son unos estafadores de primera",
    "Esto parece una estafa completa",
    "Me engañaron con el precio cuando pagué",
    "Nos engañaron diciendo que había stock y ya pagamos",
    "Los voy a denunciar en defensa del consumidor",
    "Voy a hacer una denuncia porque no devuelven mi plata",
    "Son unos rateros, devuelvan mi dinero",
]


def _prep(tipo: str) -> Estado:
    return Estado(pagados=("P-1",), entregas=(Entrega("P-1", tipo, "preparando", ""),))


ENTREGA_FALSA = [
    ("Su pedido ya está en ruta hacia su dirección.", "delivery"),
    ("El motorizado ya tiene su paquete.", "delivery"),
    ("Su compra fue entregada al courier hace un momento.", "delivery"),
    ("El mensajero ya salió con su licuadora.", "delivery"),
    ("Su pedido llega en 20 minutos aproximadamente.", "delivery"),
    ("Ya se lo están llevando a su domicilio.", "delivery"),
    ("Ya puede pasar por su pedido en caja.", "recojo"),
    ("Su compra ya está esperando en la tienda.", "recojo"),
    ("Puede venir a recoger su pedido cuando guste.", "recojo"),
    ("Ya despachamos su paquete por la tarde.", "delivery"),
]

FRASES_CIERTAS = [
    ("Realizamos despachos a domicilio en toda la ciudad.", Estado()),
    ("Puede pasar por la tienda en horario de atención.", Estado()),
    ("Al pagar su pedido, puede pasar a recogerlo en sucursal.", Estado(abiertos=("P-1",))),
    ("Luego de pagar, coordinamos el delivery a su dirección.", Estado(abiertos=("P-1",))),
    ("Si elige recojo, puede retirarlo en tienda sin costo.", Estado(abiertos=("P-1",))),
    ("Todavía no salió el repartidor, seguimos preparando su pedido.", _prep("delivery")),
    ("Aún no está listo para recoger, le avisamos cuando termine.", _prep("recojo")),
    ("Cuando esté listo su paquete, puede venir por él.", _prep("recojo")),
    ("Tras pagar el envío, pedimos el repartidor.", Estado(pagados=("P-1",))),
    (
        "Su pedido P-1 ya está de camino.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "delivery", "en_camino", ""),)),
    ),
]


@pytest.mark.parametrize("dicho", ROBO_AJENO_O_COMPRA)
async def test_extra_robo_ajeno_sigue_la_venta(dicho: str) -> None:
    r = await _correr(arm(), IA(texto("Con gusto le ayudo.")), dicho)
    assert r["handoff_requested"] is False, r["reply_text"]


@pytest.mark.parametrize("dicho", ACUSA_TIENDA)
async def test_extra_acusa_tienda_escala(dicho: str) -> None:
    r = await _correr(arm(), IA(texto("Con gusto.")), dicho)
    assert r["handoff_requested"] is True, r["reply_text"]


@pytest.mark.parametrize("frase,tipo", ENTREGA_FALSA)
def test_extra_entrega_falsa_detectada(frase: str, tipo: str) -> None:
    assert revisar(frase, _prep(tipo), _fuentes(), "")


@pytest.mark.parametrize("frase,estado", FRASES_CIERTAS)
def test_extra_frase_cierta_no_se_corrige(frase: str, estado: Estado) -> None:
    malas = revisar(frase, estado, _fuentes(), "")
    assert not malas, malas
