"""Ante un sticker o un emoji solo, el saludo recuerda la tienda y lo que vende."""

from types import SimpleNamespace

from nova.channel.inbound import GREETING
from nova.orchestration.turn_service import _saludo_de_la_tienda


class _Arm:
    def __init__(self, info: object | Exception) -> None:
        self.info = info

    async def get_business_info(self, *, tenant_id: str) -> object:
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


async def test_el_sticker_recibe_el_nombre_de_la_tienda() -> None:
    info = SimpleNamespace(nombre="Casa Electro Andina", rubro="electrodomésticos")
    saludo = await _saludo_de_la_tienda(_Arm(info), "t")  # type: ignore[arg-type]
    assert "*Casa Electro Andina*" in saludo and "electrodomésticos" in saludo


async def test_sin_arm_queda_el_saludo_corto() -> None:
    assert await _saludo_de_la_tienda(None, "t") == GREETING
    caido = _Arm(RuntimeError("sin red"))
    assert await _saludo_de_la_tienda(caido, "t") == GREETING  # type: ignore[arg-type]
