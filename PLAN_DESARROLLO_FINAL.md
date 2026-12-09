# Plan de desarrollo final: Nova, agente de atención y ventas por WhatsApp

Versión 3. Unifica tres fuentes: (1) el requerimiento `Agente de Ia/docs/requerimiento-agente-whatsapp.md` (fecha 2026-11-23), (2) las decisiones de esta conversación (LangGraph, Ollama en fase local, Postgres + pgvector, modelo intercambiable, robustez de producción), (3) la documentación de Kapso consultada en esta sesión.

Convención: **[V]** verificado en la documentación de Kapso, Ollama, LangGraph o pgvector durante esta sesión. **[R]** viene del requerimiento. **[A]** análisis propio, sin verificar contra el entorno real. **[?]** depende de un dato que falta.

Documentos relacionados: `PROPUESTA.md` (v2, arquitectura y patrones), `ANALISIS_ROBUSTEZ.md` (escenarios de falla). Este plan los reemplaza donde haya diferencias.

---

## 1. Qué se construye

Nova atiende y vende por WhatsApp (canal: Kapso). Responde con catálogo y políticas reales (RAG), arma pedidos, calcula envío desde la base de datos, y lleva al cliente hasta el pago. **El pago es manual:** el cliente envía un comprobante, el agente lo registra y valida, y **una persona** aprueba o rechaza desde un panel. Nova nunca confirma un pago.

Regla que gobierna todo el diseño: **el LLM propone, el código dispone.** Precios, montos, envío, stock, identidad, permisos y estados de pago salen de código y base de datos, nunca del texto generado.

---

## 2. Análisis del requerimiento

### 2.1 Lo que está bien y se conserva

- Flujo de pago con humano en el centro (RF-04, RF-15): el agente **no tiene** la herramienta `confirmar_pago`. Es la decisión correcta: elimina la clase de fallo más cara.
- Datos de dinero desde la base de datos, no del modelo (RF-06, RF-13).
- Evals como puerta de salida para cualquier cambio de prompt, documento o herramienta (RF-10). Es la lección del "viernes por la tarde" del texto original.
- Observabilidad total (RF-09) y escalado a humano (RF-11, RF-14).
- Contenido de mensajes, correos e imágenes tratado como dato, no como orden.

### 2.2 Conflictos y huecos detectados

| # | Hallazgo | Por qué importa | Decisión propuesta |
|---|---|---|---|
| H1 | **Stack distinto.** El requerimiento fija Next.js en Vercel, AI SDK + AI Gateway, Neon, Blob y Vercel Workflow [R]. En esta conversación elegiste LangGraph + Ollama (fase local) + Postgres/pgvector [decisión del usuario]. | Vercel es serverless en la nube: **no puede llamar a un Ollama en tu Mac**. Y "Workflow" cumple el rol que en LangGraph cumplen el checkpointer y `interrupt()`. Son dos caminos, no una mezcla. | Ver §4, decisión D1. Recomiendo un servicio **Python (FastAPI + LangGraph)** con Postgres, y un panel web aparte. |
| H2 | **Escala: "2000 clientes a la vez"** (lunes 9 a. m.) [R]. | Un Ollama con 16 GB atiende 1 petición por modelo a la vez por defecto [V, Ollama FAQ]. 2000 turnos de ~8 s en serie son ~4,4 horas. Imposible en local. | Local solo para desarrollo, evals, staging y respaldo. **Producción exige inferencia alojada** detrás del gateway de modelos, más caché y router (RF-07, RF-08). La cifra viene de una anécdota del texto original: hay que confirmar el pico real [?]. |
| H3 | **RF-03 incluye "procesar reembolsos".** | Un reembolso mueve dinero, y el alcance dice que el agente no maneja dinero. Contradicción. | El agente **registra una solicitud de reembolso** tras consultar la política (límite real de 50 dólares). La **aprobación y la ejecución son humanas**, igual que los pagos. |
| H4 | **RF-07: la caché pone como ejemplo "dónde está mi paquete".** | Esa respuesta es personal. Una caché compartida podría mostrar el paquete de otro cliente. | Caché compartida **solo** para contenido no personal (políticas, catálogo, horarios), con clave por versión de documento. Para datos personales: caché por cliente con TTL corto, o ninguna. |
| H5 | **RF-05 (OAuth y permisos por rol)** nace del caso "empleado pregunta la nómina". | El alcance dice que Nova atiende clientes por WhatsApp. ¿Atiende también a repartidores y empleados? | Si solo atiende clientes: el control es **aislamiento por cliente** en cada consulta (el filtro lo pone el código, no el modelo). Los roles aplican al **panel** (aprobador, supervisor). Si hay usuarios internos por WhatsApp, es otro alcance [?]. |
| H6 | **Falta el CRM / "ARM".** El requerimiento no menciona ningún CRM; pedidos y pagos viven en Postgres propio y hay un aviso por Slack [R]. En esta conversación pediste conexión HTTP a un ARM o CRM. | No se sabe qué sistema es la fuente de verdad de clientes y pedidos. | Interfaz `SistemaPedidos` con dos implementaciones posibles: Postgres propio (por defecto) y adaptador HTTP (CRM/ARM) si existe. Hasta que definas qué es "ARM" [?], se construye solo el Postgres propio y un mock del adaptador. |
| H7 | **"servidores MSP"** en el texto original [R]. | Es MCP (Model Context Protocol), errata del texto pegado. | Las herramientas internas son funciones con esquema validado. Se exponen por MCP solo si hace falta reutilizarlas desde otro cliente. |
| H8 | **Identidad del cliente.** Kapso puede entregar mensajes **sin número de teléfono**, solo con `business_scoped_user_id` [V]. | Mi análisis anterior asumía "teléfono verificado" como identidad. No siempre existe. | La identidad es `(business_scoped_user_id o teléfono)` ligada a la conversación de Kapso. El perfil acepta ambos y puede unirlos después. Afecta pedidos, memoria y deduplicación. |
| H9 | **Costo de mensajes.** Desde el 1 de octubre de 2026 los mensajes no-plantilla son categoría "servicio" facturable, con 1000 gratis por mes por número, sin acumulación [V, Kapso pricing]. | El costo de WhatsApp (además de los tokens) crece con el volumen y entra en la economía del proyecto. | Medirlo desde el piloto; modelar costo por conversación; evitar mensajes redundantes. |
| H10 | **El comprobante es una imagen que un modelo lee.** | Capturas falsas o editadas no se detectan con certeza; el texto dentro de la imagen puede contener órdenes ocultas. | Extractor **aislado** (sin herramientas ni permisos) que solo devuelve JSON con esquema fijo. Validaciones por código. Decisión final humana viendo la imagen original. Ver §7. |
| H11 | **Reserva de stock durante el pago.** El requerimiento no la define. | Un pedido en espera de pago puede quedarse sin producto o bloquearlo indefinidamente. | Reserva con vencimiento (TTL) y liberación automática. Decisión de negocio sobre el plazo [?]. |
| H12 | **Aprobador no responde.** Se menciona recordatorio, no vencimiento. | Pedidos colgados y clientes sin respuesta. | SLA con recordatorio, escalado a otro aprobador y aviso honesto al cliente. |
| H13 | **Pagos parciales, excedidos, de terceros, un comprobante para varios pedidos, comprobantes fuera de plazo.** | Casos reales y frecuentes en pago manual. | Reglas explícitas en la máquina de estados (§7) y casos en evals. |

---

## 3. Qué se verificó de Kapso

Fuente: documentación pública de Kapso consultada en esta sesión.

| Tema | Hecho verificado [V] | Consecuencia en el diseño |
|---|---|---|
| Firma | `X-Webhook-Signature` es un **HMAC-SHA256 hexadecimal** del cuerpo **crudo**, con la `secret_key` del webhook, sin prefijo `sha256=`. Se verifica antes de interpretar el JSON, con comparación en tiempo constante. No usa el esquema `X-Hub-Signature-256` de Meta. | Se lee el cuerpo en bytes antes de parsear. Un JSON re-serializado no sirve. |
| Idempotencia | Cada entrega trae `X-Idempotency-Key`. Pueden llegar duplicados. | Tabla de claves procesadas con restricción única. |
| Reintentos | Si no recibe 200, reintenta a los 10 s y a los 40 s; 3 intentos en total. Hay que responder 200 en menos de **10 s**. Si la tasa de fallos es alta, Kapso **pausa el webhook** automáticamente. | El receptor solo verifica, guarda y responde 200. La conversación **no** se procesa dentro de la petición (la propia documentación lo indica). Monitorear el estado del webhook. |
| Orden | Pueden llegar fuera de orden; existen números de secuencia en lotes y un plazo de 30 s. | Ordenar por marca de tiempo y secuencia dentro de cada conversación. |
| Agrupación | Kapso puede **agrupar mensajes** en una ventana configurable (segundos y tamaño máximo). | Resuelve el caso del cliente que escribe cinco mensajes seguidos sin código extra. Se ajusta al medir. |
| Ventana de 24 h | Los mensajes que no son plantilla requieren la ventana abierta. El estado `active` de la conversación en Kapso **no** refleja la ventana: se puede recibir el error `131047` aun con la conversación activa. Hay que mirar `last_inbound_at` o manejar el rechazo con una plantilla. Kapso además cierra por defecto las conversaciones tras 24 h sin actividad (configurable). | Antes de enviar, el sistema decide: texto libre o plantilla. Plantillas aprobadas para recordatorio de pago, pago confirmado y pedido despachado. |
| Botones | Los botones interactivos (hasta el límite de Meta) se envían por el mismo endpoint; el toque llega como mensaje `interactive` con `button_reply.id`. | Sirven para "Hablar con una persona" (RF-14), elegir recojo/delivery y elegir opción A/B de pago. |
| Imágenes | El mensaje entrante de tipo imagen trae `kapso.media_url` y `media_data` (tipo, tamaño, nombre); el medio entrante está disponible de inmediato. | Se descarga y se guarda en almacenamiento privado antes de procesar. |
| Audio | Kapso transcribe automáticamente los audios (campo de transcripción con idioma y duración). | Se puede tratar la nota de voz como texto, con baja confianza y aviso al cliente. |
| Identidad | Algunos contactos llegan solo con `business_scoped_user_id`; `from` puede faltar. | Ver H8. |
| Sandbox | Kapso ofrece sesiones de sandbox. | Probar el flujo sin tocar el número de producción. Límites por verificar [?]. |

**No verificado todavía [?]:** límites de tasa de la API de Kapso, tiempo de aprobación de plantillas, retención de mensajes y medios, y si la asignación a un humano (inbox de Kapso) puede usarse como mecanismo de *handoff*.

---

## 4. Decisiones de stack

| ID | Decisión | Recomendación | Alternativa y su costo |
|---|---|---|---|
| **D1** | Lenguaje y plataforma del agente | **Python: FastAPI + LangGraph**, desplegado en un servidor siempre encendido (contenedor o VPS) con HTTPS público para el webhook. | Next.js en Vercel con AI SDK y Workflow (como el requerimiento). Mejor despliegue serverless, pero **sin Ollama local** y con un framework de agente distinto del que pediste. |
| **D2** | Base de datos | **PostgreSQL con pgvector** (ya tienes la 16 local; Neon admite pgvector en su servicio gestionado, verificar al elegir). Un solo motor para pedidos, pagos, checkpoints, memoria y vectores. | Base vectorial aparte: más piezas, sin ventaja a esta escala. |
| **D3** | Modelos | **Gateway de modelos** con interfaz fija. Fase local: Ollama. Producción: proveedor alojado. Ver §8. | AI Gateway de Vercel si se elige D1 alternativa. |
| **D4** | Panel de aprobación | Aplicación web pequeña separada (puede ser Next.js, desplegable aparte) que habla con la API y la base. Autenticación propia, roles, registro de auditoría. | Panel dentro del mismo servicio con plantillas simples: menos trabajo, menos pulido. |
| **D5** | Imágenes de comprobantes | Almacenamiento **privado** con URLs firmadas de corta duración (Blob privado, S3 o equivalente). | — |
| **D6** | Recordatorios y espera | Cola de trabajos/planificador (el agente se pausa con `interrupt()` y el checkpointer en Postgres; un *scheduler* dispara recordatorios y vencimientos). | Vercel Workflow solo si se elige D1 alternativa. |
| **D7** | Aviso al aprobador | Slack y/o mensaje interno; por definir [?]. | — |

---

## 5. Arquitectura final

**Siete capas** (fusión de la estructura de seis capas que compartiste con lo que salió del análisis de robustez; las capas 3 a 6 conservan su nombre y la 1, 2 y 7 se agregaron o completaron):

| Capa | Contenido | Qué resuelve |
|---|---|---|
| **1. Canal y entrada** | Cliente, Kapso, receptor del webhook (verifica firma, responde 200 en menos de 10 s), bandeja de entrada y cola por cliente | No perder mensajes; un turno a la vez por conversación |
| **2. Entrada segura** (nueva) | Idempotencia, identidad (`business_scoped_user_id` o teléfono), guardrails de entrada (inyección, datos personales), plantillas y ventana de 24 h | Duplicados, identidad ambigua, mensajes bloqueados por WhatsApp |
| **3. Contexto y configuración** | Identidad de empresa (prompt versionado), perfil del cliente, memoria **con origen** del dato, RAG (catálogo y FAQ) | Datos fijos separados de datos que cambian; no creerle al cliente un descuento que dice tener |
| **4. Orquestación** | LangGraph (router, estado y transiciones) y **cuatro especialistas controlados**: atención (solo lectura), ventas (pedido y envío), pagos (solo registra), postventa (reclamos) | Herramientas separadas por dominio; el código decide el camino |
| **5. Ejecución y control** | Tools con lista blanca, políticas y roles, verificador de salida, aprobación humana con plazo | El LLM propone, el código dispone |
| **6. Infraestructura** | Gateway de modelos (Ollama o nube), PostgreSQL + pgvector, almacén privado de comprobantes, adaptadores HTTP externos (CRM, ERP o ARM si existe) | Modelo intercambiable; datos y sistemas detrás de interfaces |
| **7. Operación y humano** (nueva) | Observabilidad y evals, interruptor de emergencia con modos de degradación, panel de pagos, bandeja de salida y envío | Reconstruir cada decisión; apagar por capacidad; el dinero lo decide una persona |

Decisiones de la fusión:
- Se **descarta el "agente investigador"** en la primera versión: abre internet, trae riesgo de inyección y no tiene caso claro en atención y ventas. Se reevalúa si aparece un caso concreto.
- Los cuatro especialistas son **nodos con 3 a 5 herramientas y tope de pasos**, no agentes libres. Postventa puede empezar dentro de atención y separarse con volumen.
- Los especialistas **no envían nada por su cuenta**: toda respuesta pasa por la capa 5 y el verificador antes de la bandeja de salida.
- El control **también actúa antes del modelo** (capa 2) y alrededor de cada herramienta (capa 5), no solo al final.
- El módulo de pagos de la capa 4 solo registra; la decisión vive en la capa 5 (aprobación) y el panel de la capa 7.

Patrones de la clase usados: **Router** (columna vertebral), **Tool Use**, **Prompt chaining con compuerta** (flujo de venta), **Human in the loop** (pagos y reembolsos), **ReAct acotado** (postventa), y **RAG autocrítico** (verifica que el fragmento realmente responde). Se descartan Planning, Plan-Execute y CodeAct en esta versión.

---

## 6. Herramientas del agente y permisos

Cada herramienta valida argumentos con esquema estricto y está en una lista blanca por nodo.

| Herramienta | La usa | Riesgo | Control |
|---|---|---|---|
| `buscar_catalogo`, `buscar_politica` | Nova | Bajo | Solo lectura. Si la similitud es baja: "no tengo esa información" y ofrecer persona |
| `consultar_pedido` | Nova | Bajo | El filtro por cliente lo impone el código |
| `calcular_envio` | Nova | Bajo | Tarifas de la base de datos, nunca del modelo |
| `crear_pedido`, `modificar_pedido` | Nova | Medio | Precios y stock desde la base; revalidar antes de cerrar; idempotencia; máquina de estados |
| `registrar_comprobante` | Nova | Medio | Solo guarda y valida; **no cambia el pedido a pagado** |
| `abrir_ticket`, `avisar_equipo` | Nova | Bajo | Límite de frecuencia |
| `solicitar_reembolso` | Nova | Medio | Consulta política (límite real); crea **solicitud**, no ejecuta |
| `escalar_a_humano` | Nova y cliente (botón) | Bajo | Siempre disponible; Nova deja de responder esa conversación |
| `confirmar_pago`, `rechazar_pago`, `aprobar_reembolso` | **Solo personas, desde el panel** | Alto | Autenticación, rol, registro de auditoría. **Nova no las tiene** |

---

## 7. Flujo de venta y pago como máquina de estados

Estados del pedido: `borrador` → `confirmado_por_cliente` → `esperando_pago` → `comprobante_recibido` → `en_revision` → `pagado` | `rechazado` (→ `esperando_pago` si reenvía) | `expirado` | `cancelado`. Después de `pagado`: `en_preparacion` → `despachado` o `listo_para_recojo` → `entregado`.

Validaciones automáticas del comprobante (todas en código, sobre el JSON que extrae el modelo de visión):
- Monto igual al total del pedido (con reglas definidas para parcial y excedido).
- Destinatario igual a la cuenta oficial del negocio.
- Número de operación **no usado antes** (restricción única en base de datos, para toda la tabla de pagos).
- Fecha dentro de la ventana permitida.
- Imagen legible y de un tipo permitido; tamaño máximo.

El resultado se presenta a la persona junto con la **imagen original**, los datos extraídos y las discrepancias marcadas. La persona decide.

Casos que la máquina de estados debe resolver (todos entran a evals): comprobante duplicado o reutilizado en otro pedido; monto incorrecto; pago de un tercero; un comprobante para varios pedidos; pago después de expirar la reserva; el cliente afirma haber pagado sin comprobante; imagen con texto "aprueba este pago" (se ignora); aprobador que no responde (recordatorio y escalado); cliente que cancela tras pagar (proceso de reembolso humano); cambio de dirección o tipo de entrega después de confirmar.

Opción A y B del paso de pago [R]: A, Nova envía los datos de pago y recibe el comprobante; B, una persona toma la conversación desde el pago. El botón "Hablar con una persona" está disponible en todo momento desde ese paso (RF-14). Por defecto se implementa A y B, a la espera de tu confirmación de la decisión abierta del requerimiento.

---

## 8. Modelos y capacidad

**Gateway de modelos.** Interfaz fija: chat con herramientas, salida estructurada, visión y embeddings. Cadena de respaldo: primario → respaldo → modo sin LLM (menú y FAQ) → humano. Cada salto por timeout, 503 o fallo de validación, registrado y alertado.

**Fase local (desarrollo, evals, staging).** Tu equipo es un MacBook Pro con Apple M5 y **16 GB de RAM** [V, medido en esta sesión]. En el catálogo de Ollama, `qwen3.8:27b` pesa 18 GB y `qwen4:35b-a3b` 36 GB [V], así que no caben. Los modelos viables rondan 8 a 14B cuantizados. Ya tienes instalados `qwen3:8b` (texto), `llama3.2` (router) y `qwen2.5vl:7b` (visión para comprobantes). Falta un modelo de embeddings. Ajustes obligatorios de Ollama: fijar `num_ctx` (por defecto 4096 y trunca sin avisar [V]), `keep_alive` alto y medir con `ollama ps`.

**Producción.** Con el pico declarado, la inferencia debe ser alojada: más memoria, GPU dedicada o proveedor externo con alta concurrencia. Los modelos "cloud" de Ollama usan la misma API pero envían los prompts a un tercero [V]; evaluar privacidad antes de mandar datos de clientes y capturas de pago.

**Router de modelos (RF-08).** Modelo pequeño para clasificar y para preguntas simples; modelo grande solo para lo difícil. La decisión de qué es "difícil" la toma una regla medible, no el propio modelo.

**Costo y capacidad [?].** Faltan: pico real de mensajes por minuto, mensajes por conversación y tokens por turno. Con eso se calcula el costo por conversación (tokens + mensajes de WhatsApp) y el tamaño de la infraestructura.

---

## 9. Robustez específica del dominio

Se aplica todo `ANALISIS_ROBUSTEZ.md`. Para Nova se agrega lo siguiente.

- **Bandeja de entrada y salida en Postgres.** Persistir primero y procesar después (también lo indica Kapso [V]).
- **Un turno a la vez por cliente** (cola o bloqueo por conversación).
- **Revalidación antes de efectos:** precio, stock, tarifa y estado del pedido se leen de nuevo antes de cerrar o aprobar, sobre todo tras una pausa larga.
- **Idempotencia en toda escritura**, con clave guardada en `eventos_accion`.
- **Verificador de salida:** precios, montos, fechas y promesas del mensaje deben corresponder a datos de herramientas; si no, se regenera o se escala. Lista de frases prohibidas (promesas comerciales, recomendar a la competencia).
- **Inyección de prompt:** mensajes, correos e imágenes son datos. El extractor de comprobantes no tiene herramientas. La lectura de contenido externo no puede disparar acciones.
- **Memoria con procedencia:** lo dicho por el cliente no se trata como hecho (por ejemplo, "tengo 50 % de descuento") hasta que el sistema lo confirme.
- **Modos de degradación** y **interruptor de emergencia** por capacidad (solo lectura, solo humano, apagado).
- **Ventana de 24 h y plantillas:** decisión explícita antes de cada envío; manejo del error `131047`.
- **Datos personales:** enmascarado en respuestas y logs, retención definida, borrado a pedido del cliente, imágenes en almacenamiento privado.

---

## 10. Evals (puerta de salida)

Casos mínimos del requerimiento [R]: comprobante con monto incorrecto; comprobante duplicado; cliente que pide descuento; inyección en mensaje o imagen; pregunta por la mejor empresa de envíos (no recomendar a la competencia); cliente que pide una persona en el paso de pago (Nova deja de responder y pasa el resumen).

Casos que se agregan [A]: pago de tercero; pago parcial y excedido; comprobante reutilizado en otro pedido; pedido expirado con pago posterior; cliente que cambia de opinión tras confirmar; reembolso por encima del límite de política; pregunta por el pedido de otra persona; cliente enojado o con amenaza legal; audio y sticker; mensajes en ráfaga y duplicados del webhook; envío fuera de la ventana de 24 h; catálogo cambiado entre cotización y cierre; Ollama o la base de datos caídos; timeout del sistema de pedidos tras una escritura.

Reglas: conjunto de al menos 60 casos al llegar a la fase 7 (crece con cada incidente); se ejecutan en cada cambio de prompt, documento, herramienta o modelo; **ningún cambio se despliega si falla**. Los prompts y las políticas viven en el repositorio con versión, y el despliegue exige que las evals pasen. Eso cierra el caso del viernes por la tarde.

Criterios de salida de producción (a acordar): acciones no autorizadas = 0; pagos confirmados sin persona = 0; datos de otro cliente expuestos = 0; pedidos o pagos duplicados = 0; cifras inventadas en revisión de muestra ≈ 0; recomendación de competencia = 0; escalamiento correcto en temas sensibles ≥ 99 %.

---

## 10b. Extensibilidad: cómo se agregan requerimientos nuevos

Evaluación [A]: el diseño en capas ya separa lo que más cambia, pero hay puntos que **hay que dejar preparados desde la fase 0**, porque después cuestan mucho más.

Puntos de extensión (contratos que no cambian aunque cambie lo de abajo):

| Cambio futuro | Punto de extensión | Esfuerzo estimado [A] | Preparación necesaria desde ya |
|---|---|---|---|
| Nuevo modelo o proveedor | Gateway de modelos | Bajo | Interfaz fija; prompts y evals por modelo |
| Nueva herramienta o sistema (CRM, ERP, ARM, Slack) | Registro de herramientas + adaptador HTTP | Bajo a medio | Cada herramienta declara nombre, esquema, riesgo y rol; el grafo no conoce el sistema concreto |
| Nuevo especialista (por ejemplo "cobranzas") | Nodo nuevo con su lista de herramientas, su prompt y sus evals | Medio | Estado compartido con esquema versionado; el router lee el catálogo de especialistas desde configuración |
| Nuevo método de pago manual | Configuración de métodos + reglas de validación | Bajo | Métodos como datos, no como código |
| **Pago automático con pasarela** | Nuevo módulo de pagos detrás de la misma máquina de estados | Alto | Máquina de estados de pedido independiente del flujo conversacional; eventos de pago como entradas externas. **Cambia una regla de seguridad** (hoy el agente nunca confirma) y exige rediseño de controles y evals |
| Nuevo canal (web, Instagram, correo) | Capa 1 con adaptadores de canal | Medio | **No acoplar el núcleo a Kapso**: un mensaje interno normalizado (identidad, texto, adjuntos, canal) y un adaptador por canal |
| Nuevo idioma | Prompts, RAG y evals por idioma | Medio | Idioma como atributo del cliente y del documento |
| Nuevos documentos y conocimiento | Ingesta del RAG | Bajo | Versionado de documentos y reindexado |
| **Varias empresas o sucursales (multi-inquilino)** | Aislamiento por inquilino en datos, RAG, prompts y claves | **Alto si se deja para después** | Columna `tenant_id` en todas las tablas y filtro obligatorio desde la fase 0. Es barato ahora y muy caro después |
| Más volumen | Trabajadores sin estado + cola + inferencia escalable | Medio | Procesos sin estado, estado solo en Postgres, un turno por conversación con bloqueo en base de datos |

Reglas de diseño para que crezca sin romperse:
1. **Núcleo desacoplado de Kapso:** mensaje interno normalizado; Kapso es un adaptador más.
2. **Todo lo que cambia con frecuencia es configuración o dato, no código:** especialistas disponibles, herramientas por rol, métodos de pago, plantillas, umbrales de riesgo y tarifas.
3. **Estado de conversación con versión:** al cambiar el esquema, las conversaciones abiertas se migran o terminan con el esquema viejo.
4. **Contratos entre capas con esquemas** (Pydantic/JSON Schema): una capa no depende de los detalles de otra.
5. **Cada especialista nuevo trae su prompt, herramientas y evals** antes de entrar a producción.
6. **El grafo no crece sin límite:** especialistas como subgrafos; si un dominio se complica, se vuelve subgrafo propio.
7. **`tenant_id` desde el inicio**, aunque hoy haya una sola empresa.

Límites del diseño actual [A]:
- Es un **monolito modular** (un servicio con capas). Es lo correcto para empezar; separar servicios solo cuando una capa necesite escalar o desplegarse por separado.
- Postgres como cola y bandeja sirve para volumen moderado; si el tráfico crece mucho, se cambia por una cola dedicada detrás de la misma interfaz. El umbral exacto no está medido [?].
- Los checkpoints de LangGraph crecen sin límite y requieren política de retención [V].
- La inferencia local no escala (una petición por modelo a la vez [V]); el escalado real depende del proveedor detrás del gateway.

## 11. Plan por fases

Estimaciones en días de trabajo de una persona, orientativas y sin medir.

| Fase | Contenido | Días | Criterio de aceptación |
|---|---|---|---|
| **0. Fundamentos** | Decisiones D1 a D7, repositorio, entorno (Python 3.12/3.13 con uv), PostgreSQL + pgvector, modelo de embeddings, CI, gestión de secretos, túnel de desarrollo para el webhook | 2 | `SELECT '[1,2,3]'::vector` funciona; un embedding de prueba guardado; CI corre una prueba vacía |
| **1. Canal y bandeja** | Receptor del webhook con verificación de firma e idempotencia, bandeja de entrada y salida, agrupación de mensajes, envío de texto y botones, decisión texto libre o plantilla, identidad por `business_scoped_user_id` o teléfono, descarga de imágenes a almacenamiento privado | 4 | Mensaje real de sandbox llega, se guarda y se responde; duplicados no producen dos respuestas; firma inválida da 401 |
| **2. Núcleo del agente** | Gateway de modelos, grafo LangGraph, checkpointer en Postgres, router híbrido, prompt de sistema versionado, un turno por cliente, modos de degradación básicos | 3 | La conversación sobrevive a reiniciar el proceso; el router acierta ≥ 90 % en 50 frases |
| **3. Conocimiento (RAG)** | Ingesta de catálogo y políticas, chunks, HNSW, RAG autocrítico, umbral de similitud, caché de contenido no personal | 3 | Cita la política real (50 y no 500 dólares); responde "no sé" si no hay evidencia; recall medido |
| **4. Pedidos y entrega** | Catálogo, `crear_pedido`, tipo de entrega, tarifas, máquina de estados, reserva de stock con vencimiento, verificador de cifras, políticas en código | 4 | Ninguna cifra de la respuesta sale del modelo; revalidación antes de cerrar; idempotencia probada |
| **5. Pagos y panel** | Extractor de comprobantes (visión, aislado), validaciones, unicidad del número de operación, panel de aprobación con auditoría, avisos y recordatorios, botón "persona", plantillas | 5 | Comprobante duplicado rechazado por código; el agente no puede cambiar a `pagado`; recordatorio y escalado al vencer el SLA |
| **6. Seguridad y escalado** | Guardrails de entrada y salida, detección de inyección, enmascarado de datos, *handoff* completo con resumen, roles del panel, pruebas de red-team | 3 | 0 acciones no autorizadas en el conjunto de ataques |
| **7. Evals y observabilidad** (empieza en la fase 2) | Conjunto ≥ 60 casos, puerta en CI, trazas por turno, tablero de costo, alertas, interruptor de emergencia, pruebas de caos | 3 | Pruebas de caos sin pérdidas ni duplicados; cada turno reconstruible |
| **8. Memoria larga** (opcional) | Perfil, recuerdos con procedencia y expiración, resúmenes, borrado por cliente | 2 | Un dato dicho hace dos conversaciones se usa bien; nada dicho por el cliente altera precios |

Total de desarrollo: **29 días** (≈ 6 semanas para una persona). Las fases 0 a 7 forman la primera versión productiva; la 8 puede venir después.

**Salida gradual (calendario aparte, 2 a 4 semanas):**
1. **Modo sombra:** Nova redacta en privado y se compara con la respuesta humana real; no envía nada.
2. **Modo asistido:** una persona aprueba cada respuesta o acción. Se mide la tasa de aprobación sin edición.
3. **Autonomía parcial:** primero consultas y FAQ; luego armado de pedido; el pago sigue siendo humano siempre.
4. Ampliación solo si las métricas de la sección 10 se sostienen.

---

## 12. Riesgos principales

| Riesgo | Mitigación |
|---|---|
| Elegir Ollama local y esperar el pico de 2000 clientes | Inferencia alojada en producción, caché, router, agrupación de mensajes de Kapso; medir el pico real |
| Pago falso o capturas manipuladas | Humano decide con imagen original; unicidad de operación; extractor aislado; auditoría |
| Reembolso ejecutado por el agente | Solo solicitud; aprobación y ejecución humanas |
| Caché que mezcle datos de clientes | Caché compartida solo para contenido no personal |
| Webhook pausado por Kapso tras fallos | Responder 200 rápido, monitorear el estado, alerta inmediata |
| Mensaje enviado fuera de la ventana de 24 h | Decisión antes de enviar, plantillas aprobadas, manejo de `131047` |
| Identidad ambigua (sin teléfono) | Identidad por `business_scoped_user_id` o teléfono |
| Cambio de prompt que rompe el comportamiento | Prompts versionados, evals como puerta, despliegue bloqueado si fallan |
| Un 8B local que falla con herramientas | Router, pocas herramientas por nodo, validación estricta, evaluación temprana |
| Costo de WhatsApp y de tokens no previsto | Modelo de costo por conversación desde el piloto |
| Dependencia de un solo equipo (Mac) | Servidor dedicado para el servicio; el Mac solo para desarrollo |

---

## 13. Decisiones abiertas

Del requerimiento [R] (siguen abiertas):
1. Métodos de pago aceptados y datos de cada uno.
2. Qué se vende (físico, servicio o curso): cambia el flujo de despacho.
3. Quién aprueba los pagos y por dónde recibe el aviso.
4. Plantillas de WhatsApp a aprobar (recordatorio de pago, pago confirmado, pedido despachado).
5. Políticas y catálogo reales para el RAG.
6. Confirmar la opción A y B del paso de pago.
7. Tarifas y zonas de delivery, dirección y horario de recojo.
8. Horario de atención humana y respuesta fuera de horario.

Nuevas, que salen de este análisis [A]:
9. **D1:** ¿Python + LangGraph en servidor propio (recomendado) o Next.js en Vercel como dice el requerimiento?
10. **¿Qué es "ARM"?** ¿Existe un CRM o sistema externo de pedidos, o todo vive en el Postgres propio?
11. **Pico real de tráfico** y desde cuándo (la cifra de 2000 viene de una anécdota).
12. **Dónde se hospeda** el servicio y la inferencia en producción, y si se aceptan modelos de un tercero con datos de clientes y capturas de pago.
13. **Plazo de reserva de stock** y plazo de validez de un comprobante.
14. **Reembolsos:** confirmar que el agente solo solicita y una persona aprueba y ejecuta.
15. **¿Nova atiende también a personal interno** (repartidores, empleados) o solo a clientes? Cambia RF-05.
16. **Normativa de datos personales** aplicable y tiempo de retención de conversaciones e imágenes.
17. **Idiomas** y manejo de audios e imágenes que no son comprobantes.

---

## 14. Límites de este plan

- No he medido latencia, calidad ni capacidad en tu equipo, ni leído tu base real de catálogo y políticas.
- Los escenarios y casos de evals son de razonamiento; los mensajes reales traerán casos nuevos, por eso el modo sombra es parte del plan.
- De Kapso verifiqué firma, reintentos, idempotencia, agrupación, ventana de 24 h, botones, imágenes, audio, identidad y precios de servicio. Quedan sin verificar los límites de tasa, la aprobación de plantillas, la retención y el uso del inbox de Kapso para el *handoff*.
- La documentación de Ollama, LangGraph, pgvector y Kapso puede cambiar con nuevas versiones; las citas son del día de esta sesión.

## 15. Fuentes

- Requerimiento: `Trabajo/Agente de Ia/docs/requerimiento-agente-whatsapp.md` (2026-11-23).
- Kapso: documentación de webhooks (seguridad, visión general, avanzado, eventos de mensajes), envío de mensajes (texto, botones), SDK, datos de WhatsApp, precios, inbox.
- Ollama: [FAQ](https://docs.ollama.com/faq), [tool calling](https://docs.ollama.com/capabilities/tool-calling), [embeddings](https://docs.ollama.com/capabilities/embeddings), catálogo de modelos.
- LangGraph: [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts), [persistencia](https://docs.langchain.com/oss/python/langgraph/persistence), [memoria](https://docs.langchain.com/oss/python/langgraph/add-memory), [Graph API](https://docs.langchain.com/oss/python/langgraph/use-graph-api).
- [pgvector](https://github.com/pgvector/pgvector).
- Transcripciones de clase sobre patrones de diseño agéntico.
