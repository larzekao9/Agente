# Nova

Agente de IA para atención al cliente y venta por WhatsApp (canal Kapso).
Responde con el catálogo y las políticas reales del negocio, arma el pedido y lleva al cliente hasta el pago.

El catálogo, el stock, los pedidos y los pagos viven en el **ARM**, el sistema de gestión del negocio
([repositorio aparte](https://github.com/larzekao9/ARM)). Nova le habla solo por su API y guarda lo suyo:
mensajes, memoria de la conversación y trazas.

## Reglas de diseño

- **El modelo conversa y pide herramientas, el código vigila.** Claude usa las 23 herramientas cerradas contra el ARM; precios, totales, stock y resúmenes los verifica y arma el código.
- **Nova no mueve dinero.** No existe una herramienta para confirmar pagos ni reembolsar: eso lo hace una persona en el ARM.
- **Nada se crea sin un sí.** El pedido nace solo cuando en el turno anterior se mostró el resumen y el cliente confirma explícitamente.
- **El webhook solo guarda y responde 200.** Todo se procesa desde una bandeja en Postgres, sin duplicados y un turno a la vez por cliente.
- **API de Anthropic (y compatible).** En producción usa Claude (`ANTHROPIC_API_KEY`); en desarrollo puede apuntar a Ollama (`ANTHROPIC_BASE_URL=http://localhost:11434`).

## El sistema completo

```mermaid
flowchart LR
    C([Cliente en WhatsApp]) <--> K[Kapso]
    K <--> N["<b>Nova</b> · este repositorio<br/>el agente"]
    N <--> DBN[("Postgres de Nova<br/>bandejas, memoria, trazas")]
    N <--> M["Claude / API Anthropic<br/>+ embeddings opcionales"]
    N -- "consultas y pedidos" --> A["<b>ARM</b><br/>API v1 y panel del dueño"]
    A -- "avisos firmados" --> N
    A <--> DBA[("Postgres del ARM<br/>catálogo, stock, pedidos, pagos")]
    P([Persona del negocio]) --> A
```

## El recorrido de un mensaje

```mermaid
flowchart TB
    W["Webhook<br/>verifica la firma y descarta repetidos"] --> IN[("Bandeja de entrada")]
    IN --> Q["Espera a que el cliente<br/>termine de escribir"]
    Q --> H{¿Lo atiende<br/>una persona?}
    H -- sí --> SIL([El agente calla])
    H -- no --> LIM{¿Demasiados<br/>mensajes?}
    LIM -- sí --> AVISO[Un aviso y nada más]
    LIM -- no --> PRE["Prepara la entrada<br/>nota de voz a texto · opción tocada<br/>número de una lista"]
    PRE --> MEM["Carga la memoria<br/>tema, pedidos en pausa, resúmenes"]
    MEM --> G["Cerebro con herramientas<br/>(o respuesta fija en modo de emergencia)"]
    G --> SAVE["Guarda memoria, respuesta y traza<br/>en una sola transacción"]
    SAVE --> OUT[("Bandeja de salida")]
    AVISO --> OUT
    OUT --> ENV["Envío por Kapso<br/>ventana de 24 h, cortes y reintentos"]
```

## Del carrito al pago

```mermaid
sequenceDiagram
    actor C as Cliente
    participant N as Nova
    participant A as ARM
    actor P as Persona
    C->>N: «quiero 1 candado para recoger»
    N->>A: cotiza y arma el resumen
    N->>C: resumen y «¿confirma?»
    C->>N: «sí, confirmo»
    N->>A: crea el pedido (reserva stock)
    N->>C: número de pedido y cómo pagar
    C->>N: foto del comprobante
    N->>A: registra el comprobante
    N->>C: queda por validar
    P->>A: aprueba o rechaza
    A->>N: aviso firmado
    N->>C: pago confirmado o rechazado
```

El ARM lleva tres estados separados por pedido:

| Estado | Valores |
|---|---|
| Pedido | creado · confirmado · completado · cancelado |
| Pago | pendiente · por validar · pagado · rechazado · reembolsado |
| Entrega | por cotizar · cotizado · por preparar · preparando · listo para recoger · en camino · entregado |

## Cómo decide el cerebro

Hay un solo cerebro: `turno_con_herramientas` (`agente/cerebro.py`). El código resuelve primero lo que puede
y Claude atiende el resto.

```mermaid
flowchart TB
    E["Mensaje del cliente"] --> G{¿Intento de<br/>manipulación?}
    G -- sí --> R1[Rechazo fijo]
    G -- no --> B{¿Botón de envío<br/>o ubicación?}
    B -- sí --> R2[Lo registra el código en el ARM]
    B -- no --> P{¿Pide una persona<br/>o amenaza legalmente?}
    P -- sí --> R3[Pasa a una persona]
    P -- no --> C{¿Cobro o comprobante<br/>sin dudas?}
    C -- sí --> R4[Guion escrito por código]
    C -- no --> CL["Claude con 23 herramientas<br/>hasta 6 vueltas"]
    CL --> V["Revisión por código<br/>montos, códigos, promesas"]
    V -- falla --> CL
    V -- bien --> S[Respuesta]
```

Si la IA no responde, el mensaje espera en la bandeja de entrada y se reintenta. Si falla solo una
conversación, pasa a una persona. En ambos casos se conserva el carrito.

## Modos de emergencia

Se cambian en vivo con `POST /ops/emergency-switch`, por negocio.

| Modo | Qué hace |
|---|---|
| `normal` | Atiende el cerebro |
| `read_only` | Atiende consultas; no crea ni cambia nada en el ARM. Las compras pasan a una persona |
| `no_llm` | Aviso fijo y pasa a una persona |
| `human_only` | Aviso fijo y pasa a una persona |
| `off` | Aviso de mantenimiento |

## Memoria

- **De esta conversación:** tema activo (`conversation_topics`), carrito pendiente, decisiones, preguntas pendientes y hasta 3 pedidos en pausa.
- **Del cliente, de un día para otro:** resúmenes por pedido (`conversation_summaries`), recuerdos verificados (`customer_memories`) y búsqueda vectorial opcional (`MEMORIA_VECTORIAL`).
- La memoria vence a los 90 días (`MEMORY_RETENTION_DAYS`) y el cliente puede borrarla automáticamente escribiendo «confirmo borrar mis datos».

## Qué protege las respuestas

| Capa | Qué hace |
|---|---|
| Entrada | Firma del webhook, filtro de instrucciones ocultas, datos personales tapados en los registros, límite por cliente |
| Herramientas | 23 herramientas cerradas; `confirmar_pedido` exige resumen previo y un «sí» explícito; `solo_lectura` bloquea escrituras en `ejecutar()` y atajos |
| Datos | Cifras, stock, vistas y resúmenes salen del ARM y los arma el código |
| Salida | Verificador de montos, códigos, promesas y hechos (`hechos.py` y `output_verifier.py`) |
| Operación | Plazo por turno, pase a persona, modos `read_only`, `no_llm`, `human_only` y `off` |

## Estructura

| Carpeta (`src/nova`) | Contenido |
|---|---|
| `agente/` | Cerebro con herramientas, catálogo, cobro, comprobantes, hechos, horario, intenciones y vistas |
| `channel/` | Webhook de Kapso, avisos del ARM, bandeja ARM, seguimiento, envío y notas de voz |
| `security/` | Firmas, guardia de entrada, datos personales, límites, pase a persona, ventana de 24 h |
| `orchestration/` | Servicio de turnos, fila de concurrencia, bloqueo por cliente y respuestas sin cerebro |
| `execution/` | Elección de opciones, verificador de salida y lectura aislada de comprobantes |
| `memory/` | Temas, pedidos en pausa, resúmenes y borrado |
| `context/` | Historial, recuerdos y búsqueda vectorial |
| `arm/` | Cliente de la API del ARM, identidad, caché y reintentos |
| `infra/` | Gateway de Anthropic, embeddings Ollama, base de datos y almacén privado de comprobantes |
| `ops/` | Trazas, métricas, salud de IA y modos de emergencia |
| `sim/` | Simulador de WhatsApp (solo en desarrollo) |

## Requisitos

- Python 3.13 y [uv](https://docs.astral.sh/uv/)
- PostgreSQL con la extensión pgvector
- Clave de API de Anthropic (`ANTHROPIC_API_KEY`) o servidor compatible (p. ej. Ollama local)
- El ARM corriendo (por defecto en `http://localhost:3000`) y una clave de su API
- Opcional: Ollama con `bge-m3` para memoria vectorial y un modelo de [whisper.cpp](https://github.com/ggerganov/whisper.cpp) para notas de voz

## Puesta en marcha local

Todo junto y ya conectado (el ARM se busca en `../Agente + ARM`; otra ruta con `ARM_DIR`):

```bash
./levantar.sh                      # PostgreSQL, bases, ARM, Nova, avisos y WhatsApp de prueba
./levantar.sh --sin-whatsapp       # lo mismo, solo con el simulador
./levantar.sh --comprobar          # revisa la conexión de los que ya están encendidos
./levantar.sh --solo-configurar    # deja listo el .env sin encender nada
```

Con `KAPSO_API_KEY` en `.env`, Nova atiende el número de prueba de Kapso: **+56 9 2040 3095**. Solo puede escribirle un teléfono habilitado en el sandbox de Kapso. No hace falta un túnel: el script lee los mensajes cada 4 segundos.

La primera vez hace falta `ANTHROPIC_API_KEY` en `.env`. Las claves entre Nova y el ARM las crea el script.

A mano, con el `.env` ya listo, en tres terminales:

```bash
npm run dev:arm                                                    # 1. en la carpeta del ARM
uv run uvicorn nova.main:app --app-dir src --port 8000             # 2. en esta carpeta
npm run eventos:enviar                                             # 3. en la carpeta del ARM: avisos
```

| Dirección | Para qué |
|---|---|
| `http://localhost:8000/sim` | Simulador de WhatsApp con el recorrido de cada turno (no necesita Kapso) |
| `http://localhost:8000/docs` | Documentación de la API (solo en desarrollo) |
| `http://localhost:8000/health` | Estado del servicio |

Fuera de desarrollo no arranca sin `ANTHROPIC_API_KEY` ni las claves de Kapso y del ARM.

## Pruebas y calidad

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src

# Usa una base de pruebas: sin DATABASE_URL, las pruebas escriben en la base local por defecto.
export DATABASE_URL=postgresql://localhost:5432/nova_pruebas
uv run alembic upgrade head
uv run pytest -m "not integration"
uv run pytest -m integration --ignore=tests/test_arm_e2e_integration.py
```

- `tests/test_arm_e2e_integration.py` escribe en un ARM real: córrelo solo con uno de pruebas.
- `tests/test_phase7_evals_gate.py` es la puerta de salida del CI: ataques, pase a persona, pagos y datos personales.

Simulacros de carga y caídas, con Claude, Kapso, ARM y PostgreSQL de prueba:

```bash
uv run python scripts/aguante/aguante.py carga 30 100
uv run python scripts/aguante/aguante.py caidas
```
