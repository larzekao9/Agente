# Análisis y plan: la arquitectura planteada, conectada al ARM

Fecha: 12 de diciembre de 2026. Referencia del diseño: `PLAN_DESARROLLO_FINAL.md` (secciones 5, 6 y 10b).

## 1. Cómo se conecta hoy el agente con el ARM

```mermaid
flowchart LR
    C[Cliente] --> A["Agente :8000"]
    A -- "POST /api/arm/v1/operación<br/>Bearer + X-Tenant-Id + Idempotency-Key" --> R["ARM :3000"]
    R -- "cola eventos_salida<br/>enviador cada 3 s" --> E["POST /arm/events<br/>firma HMAC"]
    E --> A
```

### Comprobado

| Punto | Resultado |
|---|---|
| Operaciones que llama el agente contra las que publica el ARM | 12 de 12 coinciden, y también `contracts/arm-api-v1.schema.json` |
| Lectura real con la clave del `.env` (`informacionNegocio`, `buscarProductos`) | Responden |
| Avisos ARM → agente | 35 entregados; los últimos llegaron al chat del simulador |
| Escrituras | Llevan `Idempotency-Key` derivada del mensaje; no se reintentan solas |
| Identidad del cliente | `wa:+<teléfono>` o `bsuid:<id>` |
| Pruebas automáticas | 183 pasan, 1 omitida |

No probé en esta revisión cada escritura (crear, cancelar, devolver, comprobante) contra el ARM real.

### Límites de la conexión actual

1. **Un solo negocio por proceso.** El canal real usa `NOVA_DEFAULT_TENANT_ID` y una sola `ARM_API_KEY`. Solo el simulador maneja varios negocios. El diseño pide multi-inquilino desde el inicio: falta relacionar número de WhatsApp → negocio → clave.
2. **WhatsApp real sin probar.** `KAPSO_API_BASE_URL` apunta al Kapso falso del simulador. Las plantillas para ventana cerrada no están verificadas en Meta.
3. **El ARM también tiene cambios sin commit**, incluidas las migraciones `0024` y `0025`. Los dos repositorios dependen uno del otro y hay que guardarlos juntos.
4. **El ARM no tiene** modificar pedido ni solicitar reembolso, que el diseño sí lista.
5. La búsqueda de políticas del ARM compara palabras, no significado.

## 2. El router

Hoy hay tres capas que leen palabras: `orchestration/router.py`, las reglas de respaldo de `execution/nlu_nlg.py` y los flujos (`commerce_flow`, `postsale_flow`), que vuelven a leer la frase original después de que el modelo ya la entendió.

Con el ARM conectado, el router solo decide "persona" o "lo demás". Y esa única decisión falla:

| Mensaje | Router | Efecto |
|---|---|---|
| "tienen candados contra robo?" | humano | El agente se calla |
| "la llave tiene demanda?" | humano | El agente se calla |
| "soy consumidor frecuente, hay descuento?" | humano | El agente se calla |
| "no quiero hablar con una persona" | humano | Hace lo contrario |

Otros fallos vistos en el chat: "que productos tienes?" busca «tienes» como producto; "catalogo" se clasificó como fuera de tema y el redactor anunció un catálogo que no adjuntó; "dame la blanca" no usa la lista anterior.

## 3. Diseño contra lo construido

| Pieza del diseño | Estado | Falta |
|---|---|---|
| Canal, firma, bandejas, idempotencia | En uso | Probar con Kapso real |
| Guardrails, PII, ventana 24 h | En uso | — |
| Router con reglas y modelo | Distinto | El modelo debe elegir el especialista |
| Cuatro especialistas con herramientas | Sin uso | Nodos reales |
| Lista blanca de herramientas (`tool_registry`) | Sin uso | Conectarla a cada especialista |
| Memoria con procedencia | Sin conectar | Conectar `context/memory.py` |
| RAG de políticas y FAQ | Sin conectar | Decidir dónde vive (ver 5) |
| Verificador de salida | En uso | No detecta promesas sin datos |
| Pedidos, pagos y panel de aprobación | Viven en el ARM | Correcto según el diseño |
| Evals | Existen | Faltan conversaciones reales con el modelo |

## 4. Diseño objetivo

```mermaid
flowchart TB
    M[Mensaje] --> G["Seguridad (código)"] --> S{"Router:<br/>reglas solo para lo inequívoco,<br/>qwen3 para el resto"}
    S --> AT[Atención]
    S --> VE[Ventas]
    S --> PA[Pagos]
    S --> PO[Postventa]
    S --> HU[Humano]
    AT & VE & PA & PO --> T["Herramientas permitidas<br/>ARM /api/arm/v1"]
    T --> RD["Redacción (qwen3) + verificador"]
    HU --> RD
    RD --> F["Historial + bandeja de salida"]
```

Reglas solo para lo inequívoco: botones, imagen de comprobante y una petición explícita de persona (sin negación). El modelo devuelve el especialista **y los datos** (producto, cantidad, código de pedido) con un esquema validado. El código no vuelve a interpretar la frase. Precios, stock, pedidos y pagos salen solo del ARM, y las escrituras siguen pidiendo confirmación.

| Especialista | Operaciones del ARM permitidas |
|---|---|
| Atención (solo lectura) | `buscarProductos`, `consultarPoliticas`, `informacionNegocio` |
| Ventas | `buscarProductos`, `cotizarCarrito`, `crearPedido` |
| Pagos (nunca confirma) | `estadoDePedido`, `informacionNegocio`, `registrarComprobante` |
| Postventa | `estadoDePedido`, `cancelarPedido`, `solicitarDevolucion`, `registrarDatosDelivery`, `elegirPagoEnvio` |
| Todos | `pedirPersona` |

Las 12 operaciones quedan cubiertas.

## 5. Fases

Cada fase termina con las pruebas en verde y las conversaciones de prueba repetidas contra el ARM.

| Fase | Trabajo | Listo cuando |
|---|---|---|
| 0 | Guardar el estado actual de los dos repositorios en una rama, sin tocar `main` | Se puede volver atrás |
| 1 | Router: el modelo elige especialista y extrae datos; reglas estrictas para "persona" | Las frases de la sección 2 van donde corresponde |
| 2 | Los cuatro especialistas como nodos con su lista de herramientas; quitar la relectura por palabras | Cada operación del ARM probada desde su especialista |
| 3 | Historial y memoria del cliente en el router y los especialistas | "dame la blanca" funciona |
| 4 | Negocio según el número de WhatsApp, con su clave; prueba con Kapso real | Dos negocios aislados |
| 5 | Evals con conversaciones reales contra el modelo | La compuerta falla si el chat falla |

## Decisiones pendientes

- **Políticas:** propongo que el ARM sea la única fuente y mejorar allí la búsqueda por significado. La alternativa, copiar los documentos al RAG del agente, deja dos verdades.
- **Modificar pedido y reembolso:** requieren operaciones nuevas en el ARM o quedan fuera por ahora.

## Estado al 12/12/2026 (implementado en local, sin commit)

- **Supervisor:** qwen3 decide especialista y datos; reglas solo para pedir una persona (sin negación),
  amenaza legal, imagen de comprobante, botones de pago y la respuesta a un paso pendiente.
- **Especialistas:** nodos `specialist_*` reales con lista blanca del ARM (`execution/scoped_arm.py`);
  un mensaje con dos preguntas pasa por dos; redacta el nodo `writer`.
- **Memoria:** historial del hilo para el supervisor; último pedido y entrega preferida
  (`system_verified`) tras crear un pedido.
- **Varios negocios:** `NOVA_WHATSAPP_NUMBERS` (número → negocio y clave). Sin probar con Kapso real.
- **Evaluación real:** `PYTHONPATH=src uv run python scripts/eval_conversations.py` (30/30; no escribe en el ARM).
- **Pendiente:** búsqueda de políticas y de productos del ARM (léxica), modificar pedido y reembolsos
  (no existen en el ARM), prueba con WhatsApp real.
