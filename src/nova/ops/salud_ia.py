"""Si la IA está caída: se sabe una vez para todo el proceso y nadie insiste en vano.

Con la IA caída los mensajes quedan `pending` en la bandeja de entrada (esa es la cola) y el
rescate la prueba cada poco. Cuando contesta, se atienden todos en orden.
"""

import time

# Con la IA sana, una conversación que falla estas veces seguidas pasa a una persona.
MAX_FALLAS_PROPIAS = 3


class EnEspera(Exception):
    """El turno no se pudo atender ahora: se deshace y el mensaje sigue en la cola."""

    def __init__(self, *, ia_caida: bool) -> None:
        super().__init__("ia_caida" if ia_caida else "falla_pasajera")
        self.ia_caida = ia_caida


class _Salud:
    def __init__(self) -> None:
        self.caida_desde: float | None = None
        self.fallas: dict[int, int] = {}


_salud = _Salud()


def ia_caida() -> bool:
    return _salud.caida_desde is not None


def marcar_caida() -> bool:
    """Devuelve True solo la primera vez (para avisar una vez en el registro)."""
    if _salud.caida_desde is not None:
        return False
    _salud.caida_desde = time.monotonic()
    return True


def marcar_sana() -> float | None:
    """Devuelve cuántos segundos estuvo caída, o None si no lo estaba."""
    desde, _salud.caida_desde = _salud.caida_desde, None
    return None if desde is None else time.monotonic() - desde


def anotar_falla(conversation_id: int) -> int:
    _salud.fallas[conversation_id] = _salud.fallas.get(conversation_id, 0) + 1
    return _salud.fallas[conversation_id]


def olvidar_fallas(conversation_id: int) -> None:
    _salud.fallas.pop(conversation_id, None)


def reiniciar() -> None:
    """Para las pruebas."""
    _salud.caida_desde = None
    _salud.fallas.clear()
