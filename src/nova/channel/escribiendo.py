"""«escribiendo…» visible durante todo el turno.

WhatsApp borra el aviso a los 25 s o apenas llega cualquier respuesta. Con un solo aviso al recibir
el mensaje, quien escribe varios seguidos (o espera una respuesta larga) ve el chat quieto.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

RENOVAR_CADA = 20.0


@asynccontextmanager
async def escribiendo(
    adapter: Any, message_id: str, *, cada: float = RENOVAR_CADA
) -> AsyncIterator[None]:
    """Muestra el aviso y lo renueva hasta salir. Si falla, la respuesta sigue igual."""
    avisar = getattr(adapter, "marcar_leido_y_escribiendo", None)
    if avisar is None or not message_id:
        yield
        return

    async def _latido() -> None:
        while True:
            try:
                await avisar(message_id)
            except Exception as exc:  # noqa: BLE001 - es solo una señal para el cliente
                logger.info("indicador_escribiendo_fallo", error=str(exc)[:160])
            await asyncio.sleep(cada)

    tarea = asyncio.create_task(_latido())
    try:
        yield
    finally:
        # Se apaga antes de enviar: un aviso después de la respuesta quedaría colgado 25 s.
        tarea.cancel()
        await asyncio.gather(tarea, return_exceptions=True)
