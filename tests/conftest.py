"""Ajustes comunes de las pruebas."""

import os

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
# Ni las pruebas de integración avisan a la bandeja del ARM: escribirían en el ARM real.
os.environ.setdefault("ARM_AVISAR_BANDEJA", "0")
# Las pruebas heredadas asumen el cerebro actual y Ollama salvo que indiquen otra cosa.
os.environ.setdefault("AGENT_MODE", "actual")
os.environ.setdefault("MODEL_PROVIDER", "ollama")
