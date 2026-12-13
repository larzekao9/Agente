"""Ajustes comunes de las pruebas."""

import os

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
