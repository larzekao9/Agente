#!/usr/bin/env bash
# Levanta TODO: PostgreSQL, las bases, el ARM (3000), Nova (8000), los avisos
# y el número de prueba (sandbox) de WhatsApp: +56 9 2040 3095.
# Ctrl+C apaga lo que encendió; PostgreSQL queda encendido porque lo usan otros proyectos.
#   ./levantar.sh               levanta todo
#   ./levantar.sh --sin-whatsapp  solo el simulador
#   ./levantar.sh --comprobar   revisa la conexión de lo que ya está encendido
exec python3 "$(cd "$(dirname "$0")" && pwd)/scripts/conectar.py" "$@"
