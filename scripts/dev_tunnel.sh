#!/usr/bin/env bash
# Túnel HTTPS local para recibir webhooks de Kapso en desarrollo.
# Uso: ./scripts/dev_tunnel.sh [puerto]
set -euo pipefail

PORT="${1:-8000}"

if command -v cloudflared >/dev/null 2>&1; then
  echo "Iniciando Cloudflare Quick Tunnel hacia http://localhost:${PORT}..."
  exec cloudflared tunnel --url "http://localhost:${PORT}"
elif command -v ngrok >/dev/null 2>&1; then
  echo "Iniciando ngrok hacia http://localhost:${PORT}..."
  exec ngrok http "${PORT}"
else
  echo "No se encontró 'cloudflared' ni 'ngrok'."
  echo "Instala uno con:"
  echo "  brew install cloudflared"
  echo "  # o"
  echo "  brew install ngrok"
  exit 1
fi
