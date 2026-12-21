# Batería de pruebas

Corre conversaciones completas contra el simulador. Úsala SOLO sobre copias de las bases:
crea pedidos y comprobantes (falsos, con sello «PRUEBA»).

    createdb bateria_arm && pg_dump nova | psql -q -d bateria_arm
    createdb bateria_wa && pg_dump nova_whatsapp | psql -q -d bateria_wa
    # los pedidos sin pagar apartan stock: repónlo en la copia antes de cada corrida
    psql -d bateria_arm -c "update productos set stock=1000 where id in ('CE-002','HE-003','HE-004')"
    # sistema del negocio, en su repo:
    DATABASE_URL=postgresql://localhost:5432/bateria_arm npm --prefix arm run dev -- -p 3100
    # agente:
    DATABASE_URL=postgresql://localhost:5432/bateria_wa ARM_API_BASE_URL=http://localhost:3100 \
      MESSAGE_WAIT_SECONDS=0.3 PYTHONPATH=src uvicorn nova.main:app --port 8001
    python3 scripts/bateria/bateria.py            # todo
    python3 scripts/bateria/bateria.py pagos sql  # un grupo o un escenario
    PYTHONPATH=src .venv/bin/python scripts/bateria/reales.py   # 14 clientes realistas + juez Opus (~1 US$)
    python3 scripts/bateria/recuerdos.py          # qué recuerda de la conversación (tarda ~6 min)

Necesita Pillow. Las comprobaciones son por patrones: un fallo hay que leerlo antes de creerlo.

## Clientes reales (Casa Electro Andina)

`clientes_reales.py`: 28 clientes con todo lo implementado (ofertas, fotos, comprobantes, delivery con
botones, políticas, bandeja de atención humana). La parte humana la hace `scripts/bateria-humano.ts`
del ARM (aprobar o rechazar comprobantes, cotizar envíos, marcar listo, tomar/responder/devolver).

    createdb bat_arm && pg_dump nova | psql -q -d bat_arm
    createdb bat_wa && pg_dump nova_whatsapp_cerebro | psql -q -d bat_wa
    psql -d bat_arm -c "update productos set stock=1000 where tenant_id='casa-electro-andina-4215' and stock>0"
    # en el repo del ARM: destino de eventos y ofertas de prueba en la copia
    DATABASE_URL=postgresql://localhost:5432/bat_arm AGENTE_EVENTOS_SECRETO=<ARM_EVENTS_SECRET del agente> \
      npx tsx --env-file=.env.local scripts/bateria-humano.ts preparar http://127.0.0.1:8001/arm/events
    DATABASE_URL=postgresql://localhost:5432/bat_arm npm --prefix arm run dev -- -p 3100
    # agente, SIN clave de Kapso para que nada salga por WhatsApp real:
    DATABASE_URL=postgresql://localhost:5432/bat_wa ARM_API_BASE_URL=http://localhost:3100 KAPSO_API_KEY= \
      MESSAGE_WAIT_SECONDS=0.3 PYTHONPATH=src .venv/bin/uvicorn nova.main:app --port 8001
    python3 scripts/bateria/clientes_reales.py            # todos (BATERIA_TOPE_USD=8 por defecto)
    python3 scripts/bateria/clientes_reales.py delivery   # un grupo o un cliente

Deja `clientes_reales.json` y `clientes_reales.md` (la conversación completa de cada cliente).
