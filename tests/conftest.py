"""Ajustes comunes de las pruebas."""

import os

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
# Ni las pruebas de integración avisan a la bandeja del ARM: escribirían en el ARM real.
os.environ.setdefault("ARM_AVISAR_BANDEJA", "0")
