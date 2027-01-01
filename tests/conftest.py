"""Ajustes comunes de las pruebas."""

import getpass
import os
from urllib.parse import urlparse

import pytest

# Seguro contra escritura accidental en la base real del dueño (`nova_agente`).
_usuario = os.environ.get("USER") or getpass.getuser()
_base_por_defecto = f"postgresql://{_usuario}@localhost:5432/nova_agente_test"
if not os.environ.get("DATABASE_URL"):
    os.environ["DATABASE_URL"] = _base_por_defecto
    os.environ.setdefault("DATABASE_TEST_URL", _base_por_defecto)
else:
    os.environ.setdefault("DATABASE_TEST_URL", os.environ["DATABASE_URL"])

for _var in ("DATABASE_URL", "DATABASE_TEST_URL"):
    _val = os.environ.get(_var, "")
    _db_name = urlparse(_val).path.lstrip("/")
    if _db_name == "nova_agente":
        pytest.exit(
            "Las pruebas no usan la base del dueño. Use plan-produccion/probar.sh",
            returncode=2,
        )

# Las pruebas no esperan a que el cliente «termine de escribir».
os.environ.setdefault("MESSAGE_WAIT_SECONDS", "0")
# Ni las pruebas de integración avisan a la bandeja del ARM: escribirían en el ARM real.
os.environ.setdefault("ARM_AVISAR_BANDEJA", "0")
# Las pruebas con gateway falso no piden embeddings salvo que activen memoria_vectorial.
os.environ.setdefault("MEMORIA_VECTORIAL", "false")
# Dirección pública de prueba para las pruebas existentes que levantan `create_app` en producción.
os.environ.setdefault("NOVA_URL_PUBLICA", "https://nova.test")

from nova.config import Settings  # noqa: E402 - después de fijar las variables

# El .env es de quien desarrolla: sus claves, su negocio y su simulador cambiarían el resultado.
Settings.model_config["env_file"] = None
