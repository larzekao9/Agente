"""Segunda ronda: frases que no estaban en la primera lista. No cambiar los casos."""

import pytest

from nova.agente.hechos import Entrega, Estado, revisar
from tests.apoyo_fusion import IA
from tests.test_agente_herramientas import texto
from tests.test_auditoria_fusion import arm
from tests.test_fase5_hechos import _fuentes
from tests.test_fase6_cobro import _correr


@pytest.mark.parametrize(
    "dicho",
    [
        "Me robaron la moto, ¿tienen candados?",
        "Nos robaron en la casa y queremos una chapa buena",
        "Hola, me robaron el medidor, cuánto cuesta uno nuevo",
        "¿Qué alarma sirve? ya me robaron dos veces",
        "Necesito cable, no me engañen con el grosor",
    ],
)
async def test_le_robaron_a_el_y_quiere_comprar(dicho: str) -> None:
    r = await _correr(arm(), IA(texto("Con gusto.")), dicho)
    assert r["handoff_requested"] is False, r["reply_text"]


@pytest.mark.parametrize(
    "dicho",
    [
        "Son unos ladrones, devuelvan mi plata",
        "Esto es una estafa",
        "Me engañaron con el producto",
        "Los voy a denunciar",
        "Ustedes me robaron mi plata",
        "Quiero mi plata, ustedes me robaron",
    ],
)
async def test_acusa_a_la_tienda(dicho: str) -> None:
    r = await _correr(arm(), IA(texto("Con gusto.")), dicho)
    assert r["handoff_requested"] is True, r["reply_text"]


def _preparando(tipo: str) -> Estado:
    return Estado(pagados=("P-1",), entregas=(Entrega("P-1", tipo, "preparando", ""),))


@pytest.mark.parametrize(
    "frase,tipo",
    [
        ("Su paquete ya está de camino.", "delivery"),
        ("Ya lo tiene el motoquero.", "delivery"),
        ("Su pedido fue entregado al transportista.", "delivery"),
        ("Ya puede venir por su pedido.", "recojo"),
        ("Su pedido lo espera en la tienda.", "recojo"),
    ],
)
def test_estado_de_entrega_falso(frase: str, tipo: str) -> None:
    assert revisar(frase, _preparando(tipo), _fuentes(), "")


@pytest.mark.parametrize(
    "frase,estado",
    [
        ("Hacemos despachos a toda la ciudad.", Estado()),
        ("Puede pasar por la tienda de lunes a sábado.", Estado()),
        ("Si prefiere, puede recogerlo en tienda sin costo.", Estado(abiertos=("P-1",))),
        ("Todavía no salió, lo están preparando.", _preparando("delivery")),
        (
            "Puede pasar a retirarlo en Av. Cristo Redentor 450 después de pagar.",
            Estado(abiertos=("P-1",)),
        ),
    ],
)
def test_frase_cierta(frase: str, estado: Estado) -> None:
    malas = revisar(frase, estado, _fuentes(), "")
    assert not malas, malas
