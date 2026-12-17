"""Ajustes comunes de las pruebas."""

import asyncio
import os
import sys

# psycopg asíncrono no funciona con el bucle Proactor, el predeterminado de Windows.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
