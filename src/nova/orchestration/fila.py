"""La fila de atención: cuántos turnos corren a la vez y quién espera.

Un turno ocupa una conexión a la base mientras Claude piensa. Sin un tope, una avalancha de
clientes agota las conexiones de PostgreSQL y se caen también el panel y la entrada con PIN.
Con la fila nadie se pierde: el que no cabe espera su turno sin gastar conexiones.
"""

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

Clave = tuple[str, int]


class Fila:
    def __init__(self, a_la_vez: int) -> None:
        self._cupos = asyncio.Semaphore(max(1, a_la_vez))
        self._en_fila: set[Clave] = set()
        self._charlas: dict[Clave, asyncio.Lock] = {}
        self._usos: dict[Clave, int] = {}

    def ocupada(self, clave: Clave) -> bool:
        """Si esa conversación ya espera o se está atendiendo."""
        return clave in self._en_fila or clave in self._usos

    def anotar(self, clave: Clave) -> bool:
        """Falso si ya hay un turno esperando: ese atenderá también el mensaje nuevo."""
        if clave in self._en_fila:
            return False
        self._en_fila.add(clave)
        return True

    def borrar(self, clave: Clave) -> None:
        self._en_fila.discard(clave)

    @asynccontextmanager
    async def turno(self, clave: Clave) -> AsyncIterator[None]:
        """Una charla a la vez por cliente y, entre todos, no más que los cupos."""
        charla = self._charlas.setdefault(clave, asyncio.Lock())
        self._usos[clave] = self._usos.get(clave, 0) + 1
        adentro = False
        try:
            async with charla, self._cupos:
                adentro = True
                # Desde aquí, un mensaje nuevo se anota aparte: este turno quizá ya no lo lea.
                self._en_fila.discard(clave)
                yield
        finally:
            if not adentro:
                self._en_fila.discard(clave)
            self._usos[clave] -= 1
            if not self._usos[clave]:
                del self._usos[clave], self._charlas[clave]


_FILAS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Fila] = weakref.WeakKeyDictionary()


def la_fila(a_la_vez: int) -> Fila:
    """La fila de este proceso (una por bucle de eventos)."""
    bucle = asyncio.get_running_loop()
    if bucle not in _FILAS:
        _FILAS[bucle] = Fila(a_la_vez)
    return _FILAS[bucle]
