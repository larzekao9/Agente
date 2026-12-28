import asyncio

import pytest

from nova.channel.escribiendo import escribiendo

pytestmark = pytest.mark.asyncio


class _Canal:
    def __init__(self, falla: bool = False) -> None:
        self.avisos: list[str] = []
        self.falla = falla

    async def marcar_leido_y_escribiendo(self, message_id: str) -> None:
        self.avisos.append(message_id)
        if self.falla:
            raise RuntimeError("Kapso caído")


async def test_se_renueva_y_se_apaga_al_terminar() -> None:
    canal = _Canal()
    async with escribiendo(canal, "m1", cada=0.01):
        await asyncio.sleep(0.05)
    vistos = len(canal.avisos)
    assert vistos >= 3
    await asyncio.sleep(0.03)
    assert len(canal.avisos) == vistos


async def test_un_fallo_no_corta_la_respuesta() -> None:
    canal = _Canal(falla=True)
    async with escribiendo(canal, "m1", cada=0.01):
        await asyncio.sleep(0.03)
    assert len(canal.avisos) >= 2


async def test_sin_canal_no_hace_nada() -> None:
    async with escribiendo(None, "m1"):
        pass
