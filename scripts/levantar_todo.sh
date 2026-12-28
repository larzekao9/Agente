#!/usr/bin/env bash
# Levanta TODO para probar el agente por WhatsApp con Kapso:
#   1. ARM (puerto 3000)            -> si ya corre, lo deja como está
#   2. Agente (puerto $PUERTO)      -> con el .env de esta carpeta
#   3. Túnel HTTPS (cloudflared)    -> dirección pública nueva en cada arranque
#   4. Webhook de Kapso             -> se actualiza solo con la dirección nueva del túnel
#   5. Avisos del ARM               -> destino de eventos del negocio + envío cada 3 s
# Ctrl+C detiene lo que este script levantó (el ARM solo si lo levantó él).
#
# Uso:   ./scripts/levantar_todo.sh
# Usa el número de prueba (sandbox) de Kapso. Otro número: KAPSO_NUMERO=<phone_number_id>.
# Opcional: PUERTO=8001 (agente), ARM_DIR=/ruta/al/arm
set -u

AGENTE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ARM_DIR="${ARM_DIR:-/Users/larzekao/Desktop/Trabajo/Agente + ARM}"
PUERTO="${PUERTO:-8001}"
ENV_FILE="$AGENTE_DIR/.env"
LOG_DIR="${TMPDIR:-/tmp}/nova-levantar"
mkdir -p "$LOG_DIR"

[ -f "$ENV_FILE" ] || { echo "✗ No encuentro $ENV_FILE"; exit 1; }
command -v cloudflared >/dev/null || { echo "✗ Falta cloudflared (brew install cloudflared)"; exit 1; }
command -v uv >/dev/null || { echo "✗ Falta uv"; exit 1; }

# Lee una variable del .env (la última definida gana). No imprime secretos.
leer() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2-; }
KAPSO_API_KEY="$(leer KAPSO_API_KEY)"
# Número de prueba (+56 9 2040 3095). El de producción lo usa otro sistema: no se toca.
PHONE_ID="${KAPSO_NUMERO:-597907523413541}"
[ "$PHONE_ID" != "1106962529172354" ] || { echo "✗ Ese es el número de producción (lo usa otro sistema). No lo toco."; exit 1; }
# Gana sobre el .env: el agente responde por el mismo número del webhook.
export KAPSO_PHONE_NUMBER_ID="$PHONE_ID"
[ -n "$KAPSO_API_KEY" ] || { echo "✗ KAPSO_API_KEY vacío en .env"; exit 1; }
[ -n "$(leer KAPSO_WEBHOOK_SECRET)" ] || echo "⚠ KAPSO_WEBHOOK_SECRET vacío: el agente rechazará los mensajes (firma inválida)."
[ -n "$(leer ARM_API_KEY)" ] || echo "⚠ ARM_API_KEY vacío: el agente no podrá hablar con el ARM."

pids=()
detener() {
  trap - INT TERM EXIT
  echo; echo "■ Deteniendo lo que levanté…"
  [ ${#pids[@]} -gt 0 ] && kill "${pids[@]}" 2>/dev/null
  wait 2>/dev/null
  echo "  (El webhook de Kapso queda apuntando al túnel que se apagó; se corrige solo en el próximo arranque.)"
  exit 0
}
trap detener INT TERM EXIT

# --- 1. ARM -----------------------------------------------------------------
if lsof -iTCP:3000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "▶ ARM ya está en http://localhost:3000 (lo dejo como está)"
else
  echo "▶ Levantando ARM en http://localhost:3000"
  (cd "$ARM_DIR" && npm run dev:arm) > "$LOG_DIR/arm.log" 2>&1 &
  pids+=($!)
  for _ in $(seq 1 90); do curl -s -o /dev/null http://localhost:3000/ && break; sleep 1; done
fi
curl -s -o /dev/null http://localhost:3000/ && echo "  ✓ ARM responde" || { echo "  ✗ El ARM no respondió (mira $LOG_DIR/arm.log)"; exit 1; }

# --- 2. Agente --------------------------------------------------------------
if lsof -iTCP:"$PUERTO" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✗ El puerto $PUERTO ya está ocupado. Detén ese proceso o usa otro: PUERTO=8002 $0"
  exit 1
fi
echo "▶ Levantando agente en http://localhost:$PUERTO"
# Se quitan estas variables del shell: pisarían el .env.
(cd "$AGENTE_DIR" && env -u ANTHROPIC_BASE_URL -u ANTHROPIC_API_KEY \
  uv run uvicorn nova.main:app --app-dir src --port "$PUERTO") > "$LOG_DIR/agente.log" 2>&1 &
pids+=($!)
for _ in $(seq 1 60); do curl -s -o /dev/null "http://localhost:$PUERTO/health" && break; sleep 1; done
curl -s "http://localhost:$PUERTO/health" | grep -q '"ok"' && echo "  ✓ Agente responde" || { echo "  ✗ El agente no respondió (mira $LOG_DIR/agente.log)"; exit 1; }

# --- 3. Túnel ---------------------------------------------------------------
echo "▶ Abriendo túnel"
: > "$LOG_DIR/tunel.log"
cloudflared tunnel --url "http://localhost:$PUERTO" > "$LOG_DIR/tunel.log" 2>&1 &
pids+=($!)
URL=""
for _ in $(seq 1 40); do
  URL="$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG_DIR/tunel.log" | head -1)"
  [ -n "$URL" ] && break; sleep 1
done
[ -n "$URL" ] || { echo "  ✗ No obtuve la dirección del túnel (mira $LOG_DIR/tunel.log)"; exit 1; }
echo "  ✓ Túnel: $URL"
# El túnel tarda unos segundos en resolver.
for _ in $(seq 1 30); do curl -s -o /dev/null "$URL/health" && break; sleep 1; done
curl -s "$URL/health" | grep -q '"ok"' && echo "  ✓ El túnel llega al agente" || echo "  ⚠ El túnel aún no responde; sigo igual."

# --- 4. Webhook de Kapso ----------------------------------------------------
echo "▶ Actualizando webhook en Kapso (número $PHONE_ID)"
API="https://api.kapso.ai/platform/v1/whatsapp/phone_numbers/$PHONE_ID/webhooks"
WH_ID="$(curl -s "$API?kind=kapso" -H "X-API-Key: $KAPSO_API_KEY" \
  | python3 -c 'import sys,json
try:
    d=json.load(sys.stdin).get("data",[])
    print(d[0]["id"] if d else "")
except Exception:
    print("")')"
[ -n "$WH_ID" ] || { echo "  ✗ No encontré un webhook para ese número. Créalo una vez en Kapso (evento whatsapp.message.received) y reintenta."; exit 1; }
CODIGO="$(python3 -c 'import json,sys; print(json.dumps({"whatsapp_webhook":{"url":sys.argv[1],"active":True}}))' "$URL/webhooks/kapso" \
  | curl -s -o "$LOG_DIR/kapso_patch.json" -w '%{http_code}' -X PATCH "$API/$WH_ID" \
      -H "X-API-Key: $KAPSO_API_KEY" -H 'Content-Type: application/json' --data-binary @-)"
if [ "$CODIGO" = "200" ]; then
  echo "  ✓ Webhook actualizado → $URL/webhooks/kapso"
else
  echo "  ✗ Kapso respondió $CODIGO (mira $LOG_DIR/kapso_patch.json)"; exit 1
fi

# --- 5. Avisos del ARM al agente (pago aprobado, envío cotizado, listo…) ---------
TENANT="$(leer NOVA_DEFAULT_TENANT_ID)"
SECRETO_EVENTOS="$(leer ARM_EVENTS_SECRET)"
if [ -n "$TENANT" ] && [ -n "$SECRETO_EVENTOS" ]; then
  # Sin destino el ARM no genera los avisos; la salida trae el secreto: no se muestra.
  if (cd "$ARM_DIR" && npx tsx --env-file=.env.local scripts/crear-destino-eventos.ts \
        "$TENANT" "http://127.0.0.1:$PUERTO/arm/events" "$SECRETO_EVENTOS") >/dev/null 2>&1; then
    echo "▶ Avisos del ARM → agente configurados para $TENANT"
  else
    echo "  ⚠ No pude configurar el destino de avisos del ARM; los avisos no llegarán."
  fi
  (cd "$ARM_DIR" && npm run eventos:enviar) > "$LOG_DIR/eventos.log" 2>&1 &
  pids+=($!)
  echo "  ✓ Envío de avisos del ARM corriendo (cada 3 s)"
else
  echo "  ⚠ Falta NOVA_DEFAULT_TENANT_ID o ARM_EVENTS_SECRET en .env: los avisos del ARM no llegarán."
fi

echo
echo "════════════════════════════════════════════════════════════"
echo " TODO LISTO. Escribe por WhatsApp al número de Kapso."
echo "   ARM      http://localhost:3000"
echo "   Agente   http://localhost:$PUERTO   (simulador: /sim)"
echo "   Túnel    $URL"
echo "   Logs     $LOG_DIR/{arm,agente,tunel,eventos}.log"
echo " Ctrl+C para detener todo."
echo "════════════════════════════════════════════════════════════"
tail -f "$LOG_DIR/agente.log"
