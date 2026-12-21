#!/usr/bin/env bash
# Levanta el ARM (3000) y el agente de la rama nuevo-cerebro (8000). Ctrl+C detiene lo que levantó.
#   - Si el ARM ya está corriendo en 3000, lo deja como está y solo levanta el agente.
#   - Usa el .env de esta carpeta (router de Claude, base nova_whatsapp_cerebro).
#   - Quita ANTHROPIC_BASE_URL / ANTHROPIC_API_KEY del shell: si no, pisan el .env y el agente
#     hablaría con api.anthropic.com en vez del router.
set -u
AGENTE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ARM_DIR="${ARM_DIR:-/Users/larzekao/Desktop/Trabajo/Agente + ARM}"
RAMA="$(git -C "$AGENTE_DIR" branch --show-current)"

if [ "$RAMA" != "nuevo-cerebro" ]; then
  echo "⚠ Esta carpeta está en la rama «$RAMA», no en nuevo-cerebro. Sigo igual."
fi
if [ ! -f "$AGENTE_DIR/.env" ]; then
  echo "No encuentro $AGENTE_DIR/.env"; exit 1
fi

pids=()
detener() { trap - INT TERM EXIT; [ ${#pids[@]} -gt 0 ] && kill "${pids[@]}" 2>/dev/null; wait 2>/dev/null; exit 0; }
trap detener INT TERM EXIT

if lsof -iTCP:3000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "▶ ARM ya está en http://localhost:3000 (lo dejo como está)"
else
  echo "▶ ARM → http://localhost:3000   ($(git -C "$ARM_DIR" branch --show-current))"
  (cd "$ARM_DIR" && npm run dev:arm) 2>&1 | sed -u 's/^/[arm]    /' &
  pids+=($!)
  echo -n "… esperando al ARM"
  for _ in $(seq 1 60); do
    curl -s -o /dev/null http://localhost:3000/ && break
    echo -n "."; sleep 1
  done
  echo
fi

echo "▶ Agente ($RAMA) → http://localhost:8000   simulador: http://localhost:8000/sim"
(cd "$AGENTE_DIR" && env -u ANTHROPIC_BASE_URL -u ANTHROPIC_API_KEY \
  uv run uvicorn nova.main:app --app-dir src --port 8000) 2>&1 | sed -u 's/^/[agente] /' &
pids+=($!)
wait
