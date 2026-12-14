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
