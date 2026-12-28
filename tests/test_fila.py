"""La fila: tope de turnos, una charla por cliente y nadie perdido."""

import asyncio

import pytest

from nova.orchestration.fila import Fila

pytestmark = pytest.mark.asyncio


async def test_no_pasa_del_tope_y_atiende_a_todos() -> None:
    fila = Fila(3)
    dentro = maximo = hechos = 0

    async def turno(i: int) -> None:
        nonlocal dentro, maximo, hechos
        async with fila.turno(("t", i)):
            dentro += 1
            maximo = max(maximo, dentro)
            await asyncio.sleep(0.005)
            dentro -= 1
            hechos += 1

    await asyncio.gather(*(turno(i) for i in range(30)))
    assert (maximo, hechos) == (3, 30)
    assert not fila._charlas and not fila._usos


async def test_un_cliente_no_se_atiende_dos_veces_a_la_vez() -> None:
    fila = Fila(10)
    clave = ("t", 1)
    dentro = maximo = 0

    async def turno() -> None:
        nonlocal dentro, maximo
        async with fila.turno(clave):
            dentro += 1
            maximo = max(maximo, dentro)
            await asyncio.sleep(0.002)
            dentro -= 1

    await asyncio.gather(*(turno() for _ in range(8)))
    assert maximo == 1


async def test_mensaje_durante_el_turno_se_anota_y_los_que_esperan_no_se_repiten() -> None:
    fila = Fila(1)
    clave = ("t", 1)
    assert fila.anotar(clave)
    assert not fila.anotar(clave)
    async with fila.turno(clave):
        assert fila.anotar(clave)  # llegó mientras se contestaba: necesita su propio turno
    assert fila.ocupada(clave)  # terminar el primero no borra al que espera
    fila.borrar(clave)
    assert not fila.ocupada(clave)


async def test_si_se_cancela_la_espera_no_queda_trabada() -> None:
    fila = Fila(1)
    async with fila.turno(("t", 1)):
        fila.anotar(("t", 2))

        async def otro() -> None:
            async with fila.turno(("t", 2)):
                pass

        tarea = asyncio.create_task(otro())
        await asyncio.sleep(0)
        tarea.cancel()
        await asyncio.gather(tarea, return_exceptions=True)
    assert not fila.ocupada(("t", 2))
