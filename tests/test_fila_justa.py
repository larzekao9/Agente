"""Un negocio con muchos chats no hace esperar a los demás."""

import asyncio

from nova.orchestration.fila import Fila


async def test_el_negocio_chico_no_espera_al_grande() -> None:
    fila, orden = Fila(10, 4), []
    corriendo = {"grande": 0, "chico": 0}
    tope = {"grande": 0, "chico": 0}

    async def turno(negocio: str, n: int) -> None:
        async with fila.turno((negocio, n)):
            corriendo[negocio] += 1
            tope[negocio] = max(tope[negocio], corriendo[negocio])
            await asyncio.sleep(0.01)
            corriendo[negocio] -= 1
            orden.append(negocio)

    grandes = [asyncio.create_task(turno("grande", i)) for i in range(30)]
    await asyncio.sleep(0)
    await asyncio.gather(turno("chico", 1), *grandes)
    assert orden.index("chico") <= 4
    assert tope["grande"] == 4


async def test_se_turnan_cuando_no_alcanzan_los_cupos() -> None:
    fila, orden = Fila(1, 1), []

    async def turno(negocio: str, n: int) -> None:
        async with fila.turno((negocio, n)):
            orden.append(negocio)
            await asyncio.sleep(0)

    await asyncio.gather(*(turno(n, i) for n in ("a", "b", "c") for i in range(3)))
    assert orden == ["a", "b", "c"] * 3


async def test_cancelar_no_pierde_cupos() -> None:
    fila = Fila(2, 2)

    async def turno(n: int, segundos: float) -> None:
        async with fila.turno(("a", n)):
            await asyncio.sleep(segundos)

    tareas = [asyncio.create_task(turno(i, 5)) for i in range(6)]
    await asyncio.sleep(0.01)
    for t in tareas:
        t.cancel()
    await asyncio.gather(*tareas, return_exceptions=True)
    await asyncio.wait_for(asyncio.gather(*(turno(i, 0) for i in range(20))), 1)
    assert not fila.ocupada(("a", 1))
