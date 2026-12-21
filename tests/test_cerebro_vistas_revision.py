"""Los bloques del código en la respuesta y las reglas que impiden que el modelo los escriba."""

from types import SimpleNamespace
from typing import Any

from nova.agente.cerebro import _con_vistas
from tests.test_agente_herramientas import (
    Claude,
    _arm_con_tienda,
    herramienta,
    texto,
    turno,
)

BLOQUE = "1. *Llave*: Bs 38,00"


def _t(*vistas: str, fija: bool = False) -> Any:
    return SimpleNamespace(vistas=list(vistas), vista_fija=fija)


def test_sin_bloques_el_texto_queda_igual() -> None:
    assert _con_vistas("Hola. ¿Qué busca?", _t()) == "Hola. ¿Qué busca?"


def test_el_bloque_va_entre_la_entrada_y_la_pregunta() -> None:
    assert _con_vistas("Entrada\n\n¿Cuál?", _t(BLOQUE)) == f"Entrada\n\n{BLOQUE}\n\n¿Cuál?"


def test_un_solo_parrafo_con_pregunta_se_parte_en_entrada_y_pregunta() -> None:
    salida = _con_vistas("Esto tenemos. ¿Cuál prefiere?", _t(BLOQUE))
    assert salida == f"Esto tenemos.\n\n{BLOQUE}\n\n¿Cuál prefiere?"


def test_un_solo_parrafo_sin_pregunta_lleva_el_bloque_al_final() -> None:
    assert _con_vistas("Esto tenemos.", _t(BLOQUE)) == f"Esto tenemos.\n\n{BLOQUE}"


def test_con_vista_fija_solo_quedan_la_entrada_y_el_cierre_sin_cifras() -> None:
    texto_modelo = "¡Listo!\n\nSu total es Bs 99,00.\n\n¿Algo más?"
    assert _con_vistas(texto_modelo, _t(BLOQUE, fija=True)) == f"¡Listo!\n\n{BLOQUE}\n\n¿Algo más?"


def test_con_vista_fija_una_entrada_con_cifras_se_descarta() -> None:
    assert _con_vistas("Son Bs 99,00 en total", _t(BLOQUE, fija=True)) == BLOQUE


PRECIO_ESCRITO = 'Tenemos la Llave de paso 1/2" a Bs 38,00. ¿Le interesa?'
CHARLA = [{"role": "user", "content": "la llave de 38 bs?"}]


async def test_un_producto_con_precio_escrito_por_el_modelo_se_reescribe() -> None:
    claude = Claude(texto(PRECIO_ESCRITO), texto("Claro, se lo muestro. ¿Cuántas necesita?"))
    out = await turno(claude, _arm_con_tienda(), "tienen llave?", transcript=CHARLA)
    assert claude.vueltas == 2
    assert out["reply_text"] == "Claro, se lo muestro. ¿Cuántas necesita?"


async def test_el_mismo_texto_pasa_si_el_producto_se_mostro_con_la_herramienta() -> None:
    claude = Claude(herramienta("mostrar_productos", ids=["PL-001"]), texto(PRECIO_ESCRITO))
    out = await turno(claude, _arm_con_tienda(), "tienen llave?", transcript=CHARLA)
    assert claude.vueltas == 2
    assert "Bs 38,00" in out["reply_text"]


async def test_nombrar_un_producto_sin_precio_no_dispara_la_regla() -> None:
    claude = Claude(texto('Sí, tenemos Llave de paso 1/2". ¿Le interesa?'))
    out = await turno(claude, _arm_con_tienda(), "tienen llave?", transcript=CHARLA)
    assert claude.vueltas == 1
    assert out["reply_text"].startswith("Sí, tenemos")
