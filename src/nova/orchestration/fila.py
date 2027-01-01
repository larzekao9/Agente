"""La fila de atención: cuántos turnos corren a la vez, quién espera y a qué negocio le toca.

Un turno ocupa una conexión a la base mientras Claude piensa. Hay un tope para todos y otro por
negocio, y los negocios se turnan: uno con 30 chats no hace esperar al que tiene uno solo.
"""

import asyncio
import weakref
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

Clave = tuple[str, int]


class _Cupos:
    """Da cada cupo al negocio que lleva más tiempo sin recibir uno, sin pasar de su tope."""

    def __init__(self, total: int, por_negocio: int) -> None:
        self._libres = total
        self._por_negocio = por_negocio
        self._corriendo: dict[str, int] = {}
        self._espera: dict[str, deque[asyncio.Future[None]]] = {}
        self._turno = 0
        self._ultimo: dict[str, int] = {}

    def _siguiente(self) -> str | None:
        for negocio, cola in list(self._espera.items()):
            while cola and cola[0].done():  # se cansó de esperar
                cola.popleft()
            if not cola:
                del self._espera[negocio]
        listos = [n for n in self._espera if self._corriendo.get(n, 0) < self._por_negocio]
        return min(listos, key=lambda n: self._ultimo.get(n, 0), default=None)

    def _repartir(self) -> None:
        while self._libres > 0 and (negocio := self._siguiente()) is not None:
            self._libres -= 1
            self._corriendo[negocio] = self._corriendo.get(negocio, 0) + 1
            self._turno += 1
            self._ultimo[negocio] = self._turno
            self._espera[negocio].popleft().set_result(None)

    async def tomar(self, negocio: str) -> None:
        turno: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._espera.setdefault(negocio, deque()).append(turno)
        self._repartir()
        try:
            await turno
        except asyncio.CancelledError:
            if turno.done() and not turno.cancelled():
                self.soltar(negocio)  # ya se lo habían dado
            raise

    def soltar(self, negocio: str) -> None:
        self._libres += 1
        self._corriendo[negocio] -= 1
        if not self._corriendo[negocio]:
            del self._corriendo[negocio]
        self._repartir()


class Fila:
    def __init__(self, a_la_vez: int, por_negocio: int | None = None) -> None:
        total = max(1, a_la_vez)
        self._cupos = _Cupos(total, min(total, max(1, por_negocio or total)))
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
            async with charla:
                await self._cupos.tomar(clave[0])
                try:
                    adentro = True
                    # Desde aquí, un mensaje nuevo se anota aparte: este turno quizá ya no lo lea.
                    self._en_fila.discard(clave)
                    yield
                finally:
                    self._cupos.soltar(clave[0])
        finally:
            if not adentro:
                self._en_fila.discard(clave)
            self._usos[clave] -= 1
            if not self._usos[clave]:
                del self._usos[clave], self._charlas[clave]


_FILAS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Fila] = weakref.WeakKeyDictionary()


def la_fila(a_la_vez: int, por_negocio: int | None = None) -> Fila:
    """La fila de este proceso (una por bucle de eventos)."""
    bucle = asyncio.get_running_loop()
    if bucle not in _FILAS:
        _FILAS[bucle] = Fila(a_la_vez, por_negocio)
    return _FILAS[bucle]
