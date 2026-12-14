"""Arranque local de Nova compatible con Psycopg asíncrono en Windows."""

import asyncio
import sys

import uvicorn


def main() -> None:
    """Inicia un único proceso local; sin recarga automática ni exposición a la red."""
    server = uvicorn.Server(uvicorn.Config("nova.main:app", host="127.0.0.1", port=8000))
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
