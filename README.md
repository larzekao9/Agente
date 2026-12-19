# Nova

Agente de IA para atención al cliente y venta por WhatsApp (canal Kapso).
Responde con el catálogo y las políticas reales del negocio, arma el pedido y lleva al cliente hasta el pago.

El catálogo, el stock, los pedidos y los pagos viven en el **ARM**, el sistema de gestión del negocio
([repositorio aparte](https://github.com/larzekao9/ARM)). Nova le habla solo por su API y guarda lo suyo:
mensajes, memoria de la conversación y trazas.

## Reglas de diseño

- **El modelo elige, el código hace.** El modelo lee el mensaje y elige acciones de una lista cerrada. Precios, totales, stock y estados los pone el código con datos del ARM.
- **Nova no mueve dinero.** No existe una operación para confirmar pagos ni reembolsar: eso lo hace una persona en el ARM.
- **Nada se crea sin un sí.** El pedido nace solo cuando el cliente confirma; avisar que ya pagó no cuenta.
- **El webhook solo guarda y responde 200.** Todo se procesa desde una bandeja en Postgres, sin duplicados y un turno a la vez por cliente.
- **Modelos intercambiables.** Ollama en local o cualquier API compatible con OpenAI (`MODEL_PROVIDER=hosted`).

## El sistema completo

```mermaid
flowchart LR
    C([Cliente en WhatsApp]) <--> K[Kapso]
    K <--> N["<b>Nova</b> · este repositorio<br/>el agente"]
    N <--> DBN[("Postgres de Nova<br/>bandejas, memoria, trazas")]
    N <--> M["Modelos<br/>texto, visión, embeddings, voz"]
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
    MEM --> G["Grafo del agente<br/>plazo de 45 s"]
    G --> SAVE["Guarda memoria, respuesta y traza<br/>en una sola transacción"]
    SAVE --> OUT[("Bandeja de salida")]
    AVISO --> OUT
    OUT --> ENV["Envío por Kapso<br/>ventana de 24 h, cortes y reintentos"]
```

## El grafo del agente (LangGraph)

```mermaid
flowchart TB
    S([inicio]) --> D{"Compuerta<br/>modo de emergencia<br/>y guardia de entrada"}
    D -- "bloqueado o apagado" --> F
    D --> R["Supervisor<br/>decide el plan"]
    R --> AT[atención]
    R --> VE[ventas]
    R --> PA[pagos]
    R --> PV[postventa]
    R --> HO[persona]
    AT & VE & PA & PV --> W["Redactor<br/>junta los hechos y redacta"]
    HO -- "respuesta fija" --> F
    W --> F["Cierre<br/>verifica cifras y ordena el texto"]
    F --> E([fin])
```

Cada especialista es un subgrafo. Si el mensaje trae varias cosas, pasan varios antes de redactar, y las
consultas que no modifican nada se hacen a la vez.

### Cómo decide el supervisor

Lo que se puede saber con seguridad lo decide el código; el modelo solo lee lo que queda.
Es inequívoco: una foto, pedir una persona, un botón, la respuesta a una pregunta nuestra, un número de una lista,
«agregar 2», «sí, confirmo», «ya pagué», «nada» y el estado o la cancelación de un pedido.

```mermaid
flowchart TB
    T[Mensaje] --> A{"¿Es<br/>inequívoco?"}
    A -- sí --> P[Plan por código]
    A -- no --> TY["Corrige errores de tipeo<br/>contra el catálogo"]
    TY --> B["El modelo elige acciones<br/>de una lista cerrada"]
    B --> C["El código corrige<br/>errores conocidos"]
    C --> P2[Plan]
    B -- "no responde" --> RG["Respaldo<br/>clasificador simple o reglas"] --> P2
    P --> P2
```

## Del carrito al pago

```mermaid
sequenceDiagram
    actor C as Cliente
    participant N as Nova
    participant A as ARM
    actor P as Persona
    C->>N: «quiero 1 candado»
    N->>A: busca y cotiza
    N->>C: resumen y «¿recojo o delivery?»
    C->>N: «recojo en tienda»
    N->>C: total y «¿confirmas?»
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

## Memoria

```mermaid
flowchart LR
    subgraph CONV["De esta conversación"]
        TEMA["Tema activo<br/>carrito, decisiones, pregunta pendiente<br/>y hasta 3 pedidos en pausa"]
        HIST["Mensajes recientes"]
    end
    subgraph CLI["Del cliente, de un día para otro"]
        RES["Resumen por pedido"]
        REC["Recuerdos confirmados<br/>por el sistema"]
        VEC["Búsqueda por significado<br/>pgvector"]
    end
    CONV --> CTX[Contexto del turno]
    CLI --> CTX
    CTX --> G["Grafo del agente<br/>checkpoint por conversación"]
    G --> SAVE["Al responder se guardan<br/>tema, resumen y recuerdos"]
```

El tema guardado manda sobre el estado del grafo. La memoria vence a los 90 días
(`MEMORY_RETENTION_DAYS`) y el cliente puede pedir que se borre.

## Qué protege las respuestas

| Capa | Qué hace |
|---|---|
| Entrada | Firma del webhook, filtro de instrucciones ocultas, datos personales tapados en los registros, límite por cliente |
| Decisión | Acciones de una lista cerrada; el pedido exige confirmación |
| Datos | Cifras, stock y presupuesto salen del ARM y los escribe el código |
| Salida | Verificador de montos y códigos; se descartan frases del modelo que afirman existencias |
| Operación | Plazo por turno, pase a persona, modos `read_only`, `no_llm`, `human_only` y `off` |

## Estructura

| Carpeta (`src/nova`) | Contenido |
|---|---|
| `channel/` | Webhook de Kapso, avisos del ARM, bandejas, envío y notas de voz |
| `security/` | Firmas, guardia de entrada, datos personales, límites, pase a persona, ventana de 24 h |
| `orchestration/` | Grafo, subgrafos, supervisor, redactor y el turno completo |
| `execution/` | Carrito, postventa, elección de opciones, verificador de salida, lectura de comprobantes |
| `memory/` | Temas, pedidos en pausa, resúmenes y borrado |
| `context/` | Prompts, historial, recuerdos y búsqueda por significado |
| `arm/` | Cliente de la API del ARM, con caché y reintentos |
| `infra/` | Modelos, base de datos y almacén privado de comprobantes |
| `ops/` | Trazas, métricas y modos de emergencia |
| `sim/` | Simulador de WhatsApp (solo en desarrollo) |

## Requisitos

- Python 3.13 y [uv](https://docs.astral.sh/uv/)
- PostgreSQL con la extensión pgvector
- Proveedor externo Responses API (`MODEL_PROVIDER=responses`, `HOSTED_BASE_URL`, `HOSTED_API_KEY`, `HOSTED_MODEL`). La memoria vectorial se desactiva en este modo hasta validar embeddings. Ollama es un modo legado opcional.
- El ARM corriendo (por defecto en `http://localhost:3000`) y una clave de su API
- Opcional: un modelo de [whisper.cpp](https://github.com/ggerganov/whisper.cpp) para notas de voz

## Puesta en marcha local

```bash
uv sync
cp .env.example .env        # DATABASE_URL, ARM_API_KEY y ARM_EVENTS_SECRET
uv run alembic upgrade head
uv run python -m nova.dev_server
```

El arranque local usa `SelectorEventLoop` en Windows para Psycopg asíncrono y escucha solo en `127.0.0.1:8000`. No usa recarga automática. En el simulador, el `ARM_DEV_TOKEN` debe coincidir con ARM y se obtiene una credencial al elegir el negocio. Usa solo datos sintéticos hasta revisar la privacidad del router.

| Dirección | Para qué |
|---|---|
| `http://localhost:8000/sim` | Simulador de WhatsApp con el recorrido de cada turno (no necesita Kapso) |
| `http://localhost:8000/docs` | Documentación de la API (solo en desarrollo) |
| `http://localhost:8000/health` | Estado del servicio |

Fuera de desarrollo no arranca sin las claves de Kapso y del ARM.

## Pruebas y calidad

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest
```

La CI corre esto mismo en cada push a `main`, con una base PostgreSQL desechable y una compuerta de evals.

## Límites conocidos

- Probado con el simulador; falta probar con un número real de WhatsApp.
- El modelo local de 8B varía entre corridas; falta medir con el modelo de producción.
- Las fotos se han probado poco.
- Tras pasar a una persona el agente calla, incluso ante preguntas sencillas. Si nadie toma el caso en 15 minutos, vuelve a atender.
- Responde en español aunque le escriban en otro idioma.

## Documentos de diseño

Son planes e historial; para saber cómo funciona hoy, este README y el código.

- [PROPUESTA.md](PROPUESTA.md)
- [ANALISIS_ROBUSTEZ.md](ANALISIS_ROBUSTEZ.md)
- [PLAN_DESARROLLO_FINAL.md](PLAN_DESARROLLO_FINAL.md)
- [PLAN_ARQUITECTURA_ARM.md](PLAN_ARQUITECTURA_ARM.md)
- [PLAN_ATENCION_ROBUSTA.md](PLAN_ATENCION_ROBUSTA.md)
- [PLAN_SIMULADOR_CHAT.md](PLAN_SIMULADOR_CHAT.md)
