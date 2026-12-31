"""Ajustes comunes de las pruebas."""

import os

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
# Ni las pruebas de integración avisan a la bandeja del ARM: escribirían en el ARM real.
os.environ.setdefault("ARM_AVISAR_BANDEJA", "0")
# Las pruebas con gateway falso no piden embeddings salvo que activen memoria_vectorial.
os.environ.setdefault("MEMORIA_VECTORIAL", "false")

from nova.config import Settings  # noqa: E402 - después de fijar las variables

# El .env es de quien desarrolla: sus claves, su negocio y su simulador cambiarían el resultado.
Settings.model_config["env_file"] = None
