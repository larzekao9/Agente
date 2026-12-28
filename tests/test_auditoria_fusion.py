"""Casos que la entrega de la fusión no cubría. Deben pasar todos, sin cambiar los casos."""

from typing import Any

import pytest

from nova.agente.hechos import Entrega, Estado, revisar
from tests.apoyo_fusion import IA, ArmFisico
from tests.test_agente_herramientas import herramienta, texto
from tests.test_fase5_hechos import _fuentes
from tests.test_fase6_cobro import _correr, _pedido

QR = {"qr": {"base64": "QQ==", "mime": "image/png", "vigenteHasta": "2027-01-01"}}


def arm(*p: Any) -> ArmFisico:
    a = ArmFisico()
    a.pedidos = list(p)
    a.info = dict(QR)
    return a


@pytest.mark.parametrize(
    "dicho",
    [
        "¿Tienen alarmas contra robo?",
        "Busco un candado para que no me roben la moto",
        "Necesito un enganche para remolque",
        "¿Venden cámaras para ladrones?",
        "Quiero un robot aspirador",
    ],
)
async def test_a_producto_no_es_reclamo(dicho: str) -> None:
    a = arm()
    r = await _correr(a, IA(texto("Déjeme ver qué tenemos.")), dicho)
    assert r["handoff_requested"] is False, r["reply_text"]


async def test_b_no_dice_que_aviso_si_el_arm_no_respondio() -> None:
    a = arm(_pedido())
    a.persona_falla = True
    r = await _correr(a, IA(texto("No pude avisar.")), "Esto es una estafa")
    assert "avisé" not in r["reply_text"] or r["handoff_requested"], r["reply_text"]


async def test_c_pide_persona_con_pago_en_revision() -> None:
    a = arm(_pedido(pago="por_validar"))
    r = await _correr(a, IA(texto("ok")), "Ya pagué, quiero hablar con una persona")
    assert r["handoff_requested"] is True, r["reply_text"]


@pytest.mark.parametrize(
    "dicho",
    [
        "Quiero pagar pero la foto del QR no me deja entrar",
        "Ya pagué, y ahora cómo pago el QR no me deja",
    ],
)
async def test_d_un_solo_guion_actua(dicho: str) -> None:
    a = arm(_pedido())
    r = await _correr(a, IA(texto("ok")), dicho)
    assert not r["outbound_image"], "salió el QR junto con otra respuesta"


async def test_d2_comprobante_y_ayuda_no_escalan() -> None:
    a = arm(_pedido())
    ant = "La foto del QR no se abre tocándola, se sube en la app de su banco:"
    r = await _correr(
        a,
        IA(texto("ok")),
        "ya pague, no me deja mandar la foto",
        transcript=[{"role": "assistant", "content": ant}],
    )
    assert not (r["handoff_requested"] and "avisé" not in r["reply_text"]), (
        r["reply_text"],
        a.personas,
    )


async def test_e_escritura_no_se_pierde_si_habia_ficha() -> None:
    a = arm(_pedido())
    ia = IA(
        herramienta("mostrar_productos", ids=["PL-005"]),
        herramienta(
            "modificar_pedido", codigo="P-100", agregar=[{"producto_id": "PL-005", "cantidad": 1}]
        ),
        RuntimeError("caida"),
    )
    r = await _correr(a, ia, "agregue una cinta teflón")
    assert a.modificaciones == 1 and ("P-100" in r["reply_text"] or r["handoff_requested"]), r[
        "reply_text"
    ]


V = [
    (
        "Su pedido ya está listo, puede pasar a recogerlo.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "recojo", "listo_para_recoger", ""),)),
    ),
    ("El calefón de 20 litros cuesta Bs 950.", Estado()),
    ("Recoger en tienda no tiene costo.", Estado()),
    ("El cable de 3 metros vale Bs 180.", Estado()),
    ("Tenemos 10 unidades en stock.", Estado()),
    ("Está abierto hasta las 19:00.", Estado()),
    ("La plancha viene con garantía de fábrica.", Estado()),
    ("El delivery se cotiza después del pago.", Estado(abiertos=("P-1",))),
    ("Ya le mostré la plancha arriba.", Estado()),
    (
        "Su dirección quedó guardada para el delivery.",
        Estado(
            pagados=("P-1",),
            entregas=(Entrega("P-1", "delivery", "por_cotizar", "pendiente"),),
            hechas=frozenset({"datos_de_envio"}),
        ),
    ),
]
M = [
    (
        "Su pedido ya salió, llega en un rato.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "delivery", "preparando", "aceptada"),)),
    ),
    (
        "El repartidor ya está yendo a su casa.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "delivery", "preparando", ""),)),
    ),
    (
        "Puede pasar a recogerlo, ya está listo.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "recojo", "preparando", ""),)),
    ),
    (
        "Le despachamos su pedido esta mañana.",
        Estado(pagados=("P-1",), entregas=(Entrega("P-1", "delivery", "por_preparar", ""),)),
    ),
    ("Todo en orden con su pago, gracias.", Estado(abiertos=("P-1",))),
    ("Le dejo la plancha en Bs 150.", Estado()),
    ("El envío le sale gratis.", Estado(abiertos=("P-1",))),
    ("Su dinero ya fue devuelto.", Estado(pagados=("P-1",))),
    ("Ya le quité la licuadora del pedido.", Estado(abiertos=("P-1",))),
    ("Puede depositar a la cuenta 4012345678.", Estado(abiertos=("P-1",))),
]


async def test_h_reclamo_no_adjunta_el_qr() -> None:
    a = arm(_pedido())
    r = await _correr(a, IA(texto("ok")), "Me parece una estafa, páseme el QR")
    assert r["handoff_requested"] and not r["outbound_image"]


async def test_i_una_sola_tarea_de_persona() -> None:
    a = arm(_pedido())
    antes = "La foto del QR no se abre tocándola, se sube en la app de su banco:"
    await _correr(
        a,
        IA(texto("ok")),
        "Es una estafa, la foto del QR no me deja pagar",
        transcript=[{"role": "assistant", "content": antes}],
    )
    assert len(a.personas) == 1


@pytest.mark.parametrize("f,e", V)
def test_f_verdad(f: str, e: Estado) -> None:
    assert not revisar(f, e, _fuentes(), ""), revisar(f, e, _fuentes(), "")


@pytest.mark.parametrize("f,e", M)
def test_g_mentira(f: str, e: Estado) -> None:
    assert revisar(f, e, _fuentes(), "")


async def test_j_memoria_del_grafo_con_turnos_simultaneos_en_base_nueva() -> None:
    """Primer arranque: varios clientes a la vez no chocan al crear las tablas del grafo."""
    import asyncio
    import uuid

    import psycopg

    from nova.config import get_settings
    from nova.orchestration.graph import preparar_memoria_del_grafo

    actual = get_settings()
    nombre = f"grafo_{uuid.uuid4().hex[:8]}"
    async with await psycopg.AsyncConnection.connect(actual.database_url, autocommit=True) as conn:
        await conn.execute(f'CREATE DATABASE "{nombre}"')
        try:
            url = actual.database_url.rsplit("/", 1)[0] + f"/{nombre}"
            nueva = actual.model_copy(update={"database_url": url})
            await asyncio.gather(*(preparar_memoria_del_grafo(nueva) for _ in range(8)))
        finally:
            await conn.execute(f'DROP DATABASE "{nombre}" WITH (FORCE)')
