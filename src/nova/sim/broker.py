"""Broker SSE en memoria para empujar mensajes y estados del simulador al navegador."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any


class SseBroker:
    """Fan-out pub/sub ligero basado en colas asyncio para clientes EventSource."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def publish(self, event: str, data: dict[str, Any]) -> None:
        """Publica un evento SSE serializado a todos los navegadores conectados."""
        payload = json.dumps(data, default=str, ensure_ascii=False)
        frame = f"event: {event}\ndata: {payload}\n\n"
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(frame)

    async def subscribe(self, *, heartbeat_seconds: float = 15.0) -> AsyncIterator[str]:
        """Genera frames SSE para un cliente conectado, con latidos periódicos."""
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        try:
            yield 'event: ready\ndata: {"status":"connected"}\n\n'
            while True:
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
                    yield frame
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            self._subscribers.discard(queue)


sim_broker = SseBroker()
