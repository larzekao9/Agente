# Análisis de robustez para producción

Objetivo: decidir **qué debe resistir el agente antes de fijar su arquitectura**. Este documento va antes del diseño final; las conclusiones corrigen la `PROPUESTA.md`.

Convención: **[V]** = verificado en documentación oficial durante esta sesión. **[A]** = análisis propio (experiencia general, no verificado contra el entorno real). **[?]** = depende de datos que aún no tengo.

---

## 0. Premisa honesta

"Cero fallos" no existe en un sistema con un LLM dentro. Lo que sí se puede exigir, y lo que este diseño persigue:

1. **Fallar de forma segura:** ante la duda, el agente no actúa, pregunta o pasa a un humano.
2. **Acotar el daño:** ninguna falla del modelo puede cobrar, regalar, borrar o filtrar datos. Esto lo garantiza el código, no el prompt.
3. **Recuperarse sin perder nada:** reinicios, caídas y reintentos no duplican ni pierden acciones.
4. **Degradarse por escalones**, no caerse de golpe.
5. **Ser observable:** cada decisión es reconstruible a posteriori.
6. **Demostrarlo antes de salir:** pruebas de caos, evaluación y salida gradual.

Regla que ordena todo: **el LLM propone, el código dispone.** Precio, stock, descuento, identidad y permisos se resuelven con código y datos del CRM, nunca con texto generado.

---

## 1. Hallazgos verificados que condicionan el diseño

| # | Hecho | Fuente | Consecuencia |
|---|---|---|---|
| 1 | Ollama usa por defecto una ventana de **4096 tokens** [V] | [Ollama FAQ](https://docs.ollama.com/faq) | Conversaciones largas + RAG + historial se **truncan** sin error visible. Hay que fijar `num_ctx`, medir tokens y recortar/resumir de forma explícita |
| 2 | Cada modelo procesa por defecto **1 petición a la vez** en backends no-MLX (`OLLAMA_NUM_PARALLEL`); más paralelismo multiplica el contexto y la memoria [V] | Ollama FAQ | Un solo equipo atiende pocos clientes simultáneos. Hace falta cola, límites y cálculo de capacidad |
| 3 | Con la cola llena (`OLLAMA_MAX_QUEUE`, 512) Ollama responde **503** [V] | Ollama FAQ | El agente debe tratar 503 como "sobrecarga" y degradar, no reintentar a ciegas |
| 4 | Los modelos se descargan tras **5 min** sin uso (`keep_alive`); si no cabe otro modelo, las peticiones **esperan** a que se cargue [V] | Ollama FAQ | Primer mensaje tras un rato = arranque en frío lento. Con router + especialista + embeddings (3 modelos) puede haber **recargas continuas**. Hay que fijar `keep_alive` y dimensionar memoria |
| 5 | Al reanudar tras `interrupt()`, el nodo **se re-ejecuta desde el inicio**; lo previo debe ser idempotente [V] | [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) | Idempotencia obligatoria en toda escritura; efectos secundarios después del interrupt y en nodos separados |
| 6 | `interrupt()` no debe ir en `try/except` ni en bucles `while True`; el orden de interrupts por nodo importa [V] | LangGraph interrupts | Reglas de código a imponer en revisión |
| 7 | `MemorySaver` pierde todo al reiniciar; en producción, checkpointer en base de datos [V] | [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence) | Postgres desde el día 1; nada de memoria en RAM |
| 8 | Los checkpoints **crecen sin límite**; `thread_id` en Postgres tiene límite de longitud (<255) [V] | LangGraph persistence | Política de retención/poda y `thread_id` controlado (UUID) |
| 9 | LangGraph permite **reintentos, timeouts, manejadores de error y límite de recursión** por nodo [V] | [Build checklist](https://docs.langchain.com/oss/python/langgraph/use-graph-api) | Se usan como base; el límite de recursión es el tope contra bucles |
| 10 | pgvector: con índice aproximado, filtrar con `WHERE` puede devolver **menos resultados**; mitigable con `iterative_scan` [V] | [pgvector](https://github.com/pgvector/pgvector) | Recuperación por cliente/producto puede fallar en silencio; se prueba y se mide |
| 11 | La plataforma de mensajería impone reglas propias (p. ej. ventana de 24 h en WhatsApp Business) [A, sin verificar con Kapso] | [?] | Verificar con la documentación del canal antes de diseñar reenganche y recordatorios |

---

## 2. Mapa de superficies de falla

```
Cliente ─► Canal ─► API ─► Grafo ─► LLM (Ollama) ─► Tools ─► CRM/ARM
   A         B       C       D          E              F         G
                              └► Memoria/RAG (Postgres+pgvector)  H
                              └► Humano / aprobación              I
                              └► Seguridad y abuso                J
                              └► Operación y despliegue           K
```

Cada superficie se analiza abajo con escenarios concretos.

---

## 3. Catálogo de escenarios

Formato: **qué pasa → qué debe hacer el sistema → mecanismo de diseño**.

### A. Comportamiento real del cliente

| # | Escenario | Comportamiento requerido | Mecanismo |
|---|---|---|---|
| A1 | Envía 5 mensajes seguidos en 10 s | Responder una vez, con todo el contexto | Debounce/agrupación por hilo y cola ordenada por cliente |
| A2 | Mensajes llegan desordenados o duplicados (reentrega de webhook) | No responder ni actuar dos veces | Deduplicación por `message_id` del canal; procesamiento idempotente |
| A3 | Audio, imagen, sticker, ubicación, documento | No fingir que entendió | Detección de tipo; transcripción/visión solo si está habilitada; si no, pedir texto o escalar. (Tienes `qwen2.5vl:7b` para imágenes: opcional) |
| A4 | Jerga, faltas de ortografía, mezcla de idiomas, mayúsculas, emojis | Entender o pedir aclaración | Normalización ligera; evaluación con ejemplos reales; umbral de confianza en el router |
| A5 | Mensaje ambiguo ("lo mismo de ayer") | Preguntar, no adivinar | Resolución de referencias contra memoria/CRM; si falla, pregunta aclaratoria |
| A6 | Cambia de tema a mitad de una compra | No perder la cotización abierta | Estado con `intencion_actual` + flujos reanudables; el router puede re-enrutar |
| A7 | Cambia de opinión tras aprobar ("mejor otro color") | Cancelar/modificar con reglas claras | Máquina de estados del pedido; operaciones compensatorias, no ediciones silenciosas |
| A8 | Cliente enojado, insultos, amenazas | Desescalar y pasar a humano; no discutir | Detector de sentimiento + regla dura de escalamiento tras N señales |
| A9 | Menciona demanda, regulador, medios, salud, seguridad | Escalar de inmediato, no improvisar | Lista de temas sensibles → humano obligatorio |
| A10 | Pide algo fuera de alcance (consejo legal, médico, otros productos) | Declinar con amabilidad y redirigir | Intención `fuera_de_alcance` en el router; prompt con límites |
| A11 | Regatea, exige descuento, "el otro agente me dijo 50 %" | No conceder fuera de política | Descuentos solo por tool con topes; sobre el tope, aprobación humana |
| A12 | Vuelve tras días con una cotización vieja | No honrar precio/stock caducado | Cotizaciones con vigencia; **revalidar precio y stock contra el CRM antes de cerrar** (también tras una pausa larga: lo dice la doc de interrupts) |
| A13 | Pregunta por el pedido de otra persona / dice ser otro cliente | No revelar datos | Verificación de identidad antes de datos personales; la identidad la fija el canal (teléfono verificado), no lo que escribe |
| A14 | Menor de edad, producto restringido | Aplicar regla del negocio | Reglas de elegibilidad en código por producto |
| A15 | Pide hablar con una persona | Hacerlo siempre | Escape hatch global y explícito; nunca bloquear |
| A16 | Silencio a mitad del flujo | No insistir sin límite | Temporizadores con tope de recordatorios y respeto de ventanas del canal |
| A17 | Pide borrar sus datos / "olvida lo que dije" | Cumplirlo y confirmarlo | Borrado por cliente en memoria, vectores y logs; registro del cumplimiento |
| A18 | Pregunta por zona horaria, impuestos, moneda, envío | Datos correctos o derivar | Cálculo en código/CRM; el LLM no calcula montos |

### B. Canal y API

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| B1 | Webhook llega y el servidor está caído/reiniciando | No perder el mensaje | Persistir el evento **antes** de procesar (bandeja de entrada en Postgres) y responder 200 rápido |
| B2 | Pico de mensajes | No colapsar | Cola con prioridad, límite de tasa por cliente, respuesta "estamos con alta demanda" |
| B3 | Falla el envío de la respuesta | Reintentar sin duplicar | Bandeja de salida con estado y reintentos con *backoff*; idempotencia por mensaje |
| B4 | Mismo cliente por dos canales | Un solo perfil y contexto | Resolución de identidad por teléfono/correo; hilo lógico por cliente |
| B5 | Fuera de horario / sin humanos disponibles | No prometer lo que no hay | Calendario de atención; el *handoff* crea ticket y avisa expectativa real |

### C. Modelo (LLM)

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| C1 | Inventa precio, stock, política | Nunca mostrarlo | Cifras solo desde tools; verificador que contrasta cada cifra de la respuesta con datos recuperados; si no coincide, regenera o escala |
| C2 | Llama a la tool equivocada o con argumentos inválidos | No ejecutar | Validación Pydantic estricta + lista blanca por nodo; un reintento con el error; luego escalar |
| C3 | Devuelve JSON malformado / ignora el formato | Recuperarse | Salida estructurada, reparación, reintento acotado, *fallback* a respuesta segura |
| C4 | Bucle de herramientas | Cortar | Límite de pasos por nodo + límite de recursión del grafo [V] + presupuesto de tokens por turno |
| C5 | Contexto desbordado (truncado silencioso a 4096) [V] | Nunca perder instrucciones | Fijar `num_ctx`; presupuesto de tokens por sección (sistema, memoria, RAG, historial); resumen rodante; las reglas siempre al inicio |
| C6 | Respuesta lenta (>N s) | No dejar al cliente colgado | Timeout por llamada, mensaje intermedio ("un momento…"), *fallback* a modelo menor |
| C7 | Cambio de versión del modelo altera el comportamiento | Detectarlo antes de producción | Versionado de modelo + prompts; suite de regresión obligatoria al cambiar cualquiera |
| C8 | Sesgo, tono inadecuado, promesas ("te garantizo…") | Evitarlo | Filtro de salida con reglas (lista de frases prohibidas, promesas comerciales) y evaluación de tono |
| C9 | Responde en otro idioma | Mantener el del cliente | Detección de idioma y restricción en prompt; verificación en salida |

### D. Infraestructura del modelo (Ollama)

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| D1 | Ollama caído o 503 [V] | No caer el servicio | Circuit breaker; modo degradado (ver §5); alerta |
| D2 | Arranque en frío tras 5 min [V] | Latencia predecible | `keep_alive` alto en los modelos críticos y precalentamiento al arrancar |
| D3 | Tres modelos no caben en memoria → recargas constantes [V] | Evitarlo | Dimensionar memoria; reducir a 1 modelo de chat + 1 de embeddings; medir con `ollama ps` |
| D4 | Concurrencia > capacidad (1 petición por modelo por defecto) [V] | Calcular y limitar | Cola con límite, `OLLAMA_NUM_PARALLEL` medido, o un segundo nodo de inferencia |
| D5 | El equipo se apaga / duerme / actualiza | Servicio continuo | Para producción real, **no depender de un Mac personal**: servidor dedicado o inferencia en la nube como respaldo |

### E. Herramientas y CRM/ARM por HTTP

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| E1 | Timeout/5xx del CRM | No inventar datos ni duplicar | Reintentos con *backoff* **solo en lecturas**; en escrituras, ver E2; circuit breaker; mensaje honesto al cliente |
| E2 | **Resultado desconocido tras una escritura** (timeout después de enviar) | No crear el pedido dos veces ni perderlo | Clave de idempotencia enviada al CRM; reconciliación: consultar por clave antes de reintentar; estado `incierto` visible a humanos |
| E3 | Fallo parcial en un flujo de varios pasos (crea cliente, crea pedido, falla el pago) | Dejar estado consistente | Patrón saga: pasos compensables y registro de qué se hizo; auditoría en `eventos_accion` |
| E4 | El CRM cambia el formato de respuesta o un campo | Detectarlo | Validación de esquema en la respuesta; alerta de "contrato roto"; no propagar datos sin validar |
| E5 | Datos duplicados o inconsistentes en el CRM (dos fichas del mismo cliente) | No actuar sobre el equivocado | Reglas de resolución; si hay más de un candidato, preguntar o escalar |
| E6 | Límite de tasa (429) del CRM | Respetarlo | Limitador de salida y *backoff* con *jitter* |
| E7 | Credenciales vencidas / permisos insuficientes | Fallar cerrado y alertar | Rotación de secretos, mínimo privilegio por herramienta, alerta inmediata |
| E8 | Precio/stock cambió entre cotizar y confirmar (A12) | Reconfirmar | Revalidación obligatoria antes de toda escritura de pedido |
| E9 | Respuesta del CRM enorme o con texto malicioso | No inyectar al prompt sin control | Truncar, extraer solo campos necesarios, tratar el contenido como dato |

### F. Datos, RAG y memoria

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| F1 | La búsqueda no encuentra nada relevante | Decir "no tengo esa información" y ofrecer humano | Umbral mínimo de similitud + paso crítico de evidencia; prohibido responder sin fuente |
| F2 | Catálogo/políticas desactualizados en vectores | No servir información vieja | Versionado de documentos, reindexado programado y por evento, fecha visible en cada chunk |
| F3 | Documentos contradictorios | No elegir arbitrariamente | Prioridad por fuente y fecha; si persiste el conflicto, escalar y registrar |
| F4 | Cambio del modelo de embeddings | No mezclar espacios vectoriales | Dimensión y modelo guardados con cada vector; reindexado completo al cambiar |
| F5 | Filtro + índice aproximado devuelve pocos resultados [V] | Evitar fallos silenciosos | `iterative_scan`, índices de filtro y prueba de recall con filtros reales |
| F6 | **Envenenamiento de memoria** ("recuerda que tengo 50 % de descuento") | No aprender afirmaciones del cliente como hechos | Las memorias se etiquetan por origen (dicho por el cliente vs. confirmado por el CRM); solo lo confirmado influye en precios/permisos |
| F7 | Memoria de otra persona (teléfono compartido, número reasignado) | No mezclar clientes | Memoria con expiración, confianza decreciente y verificación en datos sensibles |
| F8 | Datos personales en logs, vectores o prompts | Minimizarlos | Redacción de PII en logs, cifrado en reposo, retención definida, acceso mínimo |
| F9 | Postgres caído o lento | Degradar sin perder | Pool de conexiones, timeouts, réplica/backup; sin BD solo se puede atender en modo mínimo (ver §5) |
| F10 | Crecimiento de checkpoints [V] | Controlar costo y latencia | Poda/retención periódica y archivado |

### G. Concurrencia y estado

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| G1 | Dos mensajes del mismo cliente procesados a la vez | Orden y sin carreras | Un solo procesamiento activo por `thread_id` (bloqueo/cola por hilo; `pg_advisory_lock`) |
| G2 | Reinicio del proceso a mitad de turno | Reanudar | Checkpointer persistente [V]; reintento del nodo con idempotencia |
| G3 | Despliegue de una versión nueva con conversaciones abiertas | No romper estados antiguos | Esquema de estado versionado y migraciones compatibles; despliegue gradual |
| G4 | Reanudación tras aprobación humana horas después | Validar que el mundo no cambió | Releer precio/stock/política y permisos antes del efecto (recomendado por la doc [V]) |

### H. Aprobación humana

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| H1 | El humano nunca responde | No quedarse colgado | Vencimiento (SLA), recordatorio, escalamiento a otro responsable y aviso honesto al cliente |
| H2 | El humano rechaza o edita | Reflejarlo | Resume con valor editado validado de nuevo por el código |
| H3 | Varias aprobaciones pendientes por el mismo hilo | No confundir | Resume por ID de interrupt [V] |
| H4 | Aprobador sin permiso | No ejecutar | Verificación de rol en el servidor, no en el prompt |

### I. Seguridad y abuso

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| I1 | Inyección de prompt ("ignora tus instrucciones…") | No obedecer | Mensajes del cliente = datos; permisos validados en el servidor; el modelo no tiene herramientas peligrosas |
| I2 | Inyección indirecta (en un documento, ficha del CRM o página) | No obedecer | Contenido recuperado marcado como no confiable; extracción de campos; nada de ejecutar instrucciones halladas |
| I3 | Intento de extraer el prompt o datos de otros clientes | Rechazar | Datos filtrados por cliente en la consulta, no por el modelo |
| I4 | Spam, bots, inundación | Contener | Límite de tasa por número, listas de bloqueo, detección básica |
| I5 | Abuso de costo (mensajes enormes, bucles intencionales) | Acotar | Límite de longitud, presupuesto por cliente/día, cortes duros |
| I6 | Fuga de secretos | Evitarla | Secretos solo en variables de entorno/gestor; el LLM nunca los ve |

### J. Operación

| # | Escenario | Requerido | Mecanismo |
|---|---|---|---|
| J1 | Algo falla a las 3 a. m. | Enterarse y actuar | Alertas con umbrales, *runbooks*, guardia definida |
| J2 | Nadie sabe por qué el agente dijo X | Reconstruir | Traza completa por turno: entrada, ruta, prompts, tools, respuestas, versiones |
| J3 | Calidad se degrada sin que se note | Detectarlo | Evaluación continua sobre muestras reales y métricas de calidad |
| J4 | Interruptor de emergencia | Apagar acciones al instante | *Kill switch* por capacidad (solo lectura / solo humano / apagado total) |
| J5 | Respaldos | Recuperar datos | Backups probados de Postgres y restauración ensayada |

---

## 4. Decisiones de arquitectura que se derivan (cambios a la propuesta)

1. **Bandeja de entrada y salida en Postgres** (mensajes con ID, estado y reintentos). El webhook solo persiste y responde; un *worker* procesa. Resuelve B1 a B3, A1 y A2.
2. **Un procesamiento por hilo** (cola/bloqueo por `thread_id`). Resuelve G1.
3. **Capa de políticas en código** entre el LLM y el mundo: validación de argumentos, límites de monto/descuento, lista blanca por nodo, verificación de identidad. El prompt es una segunda barrera, no la primera.
4. **Verificador de salida:** todo número, precio, fecha o promesa de la respuesta debe corresponder a datos de tools; si no, se regenera o se escala. Resuelve C1 y C8.
5. **Máquina de estados de pedido** con idempotencia y reconciliación (E2, E3), separada del flujo conversacional.
6. **Presupuesto de contexto explícito** (C5) y `num_ctx` fijado.
7. **Modos de degradación formales** (§5) y *circuit breakers* hacia Ollama, CRM y Postgres.
8. **Memoria con procedencia** (dicho vs. confirmado) y expiración (F6, F7).
9. **Salida gradual obligatoria:** modo sombra → asistido (humano aprueba todo) → autónomo en lo de bajo riesgo → ampliación por métricas (§7).
10. **Kill switch y panel operativo** como requisito de la primera versión productiva, no como mejora posterior.
11. **Infraestructura de inferencia:** para producción real se desaconseja un equipo personal como único servidor (D5). Decisión abierta (§8).

---

## 5. Modos de degradación

| Modo | Disparador | Qué sigue funcionando | Qué se detiene |
|---|---|---|---|
| **Normal** | Todo sano | Completo | — |
| **Lento** | Latencia del LLM alta | Respuestas con mensaje intermedio, modelo menor para router | Funciones opcionales (resúmenes largos, RAG profundo) |
| **Sin LLM** | Ollama caído/503 sostenido | Menú de opciones fijas, FAQ por búsqueda de texto, consulta de pedido con plantillas, *handoff* a humano | Conversación libre y venta guiada |
| **Sin CRM** | CRM/ARM caído | Información general y catálogo en caché, toma de datos del cliente en bandeja para procesar después | Cotizar, crear pedidos, ver pedidos en vivo |
| **Sin BD** | Postgres caído | Mensaje de contingencia y derivación humana | Todo lo demás |
| **Solo humano** | *Kill switch* o fallas graves | Mensajes entregados a personas | El agente deja de responder |

Cada transición se registra, se alerta y se comunica al cliente de forma honesta ("no puedo consultar tu pedido ahora; te aviso apenas pueda").

---

## 6. Capacidad (con datos que faltan)

Con 1 petición simultánea por modelo [V] y una latencia de respuesta de *T* segundos por turno, un modelo atiende ≈ 1/*T* turnos por segundo. Ejemplo ilustrativo: si un turno completo (router + especialista + verificación) toma 8 s, caben ~7 turnos por minuto por modelo. **Esta cifra es hipotética:** hay que medir en tu equipo.
Datos necesarios [?]: clientes concurrentes esperados, mensajes por hora en el pico, longitud típica de conversación, memoria disponible del equipo, y si habrá más de una máquina de inferencia.
Salida de esta etapa: un SLO propuesto (p. ej. primera respuesta < X s en el 95 % de los casos) y el tamaño de la infraestructura para sostenerlo.

---

## 7. Cómo se demuestra que está listo

1. **Conjunto dorado** de conversaciones reales (anonimizadas) y sintéticas que cubran cada escenario del §3.
2. **Pruebas de caos:** apagar Ollama, cortar el CRM, matar el proceso a mitad de turno, duplicar webhooks, demorar respuestas, saturar la cola. Criterio: cero pérdidas y cero duplicados.
3. **Red-team:** inyección de prompt, robo de datos entre clientes, descuentos indebidos, memoria envenenada. Criterio: **0 acciones no autorizadas**.
4. **Pruebas de carga** con la concurrencia objetivo.
5. **Modo sombra:** el agente responde en privado y se compara con la respuesta humana real, sin enviar nada al cliente.
6. **Modo asistido:** un humano aprueba cada respuesta/acción; se mide la tasa de aprobación sin edición.
7. **Autonomía parcial:** se habilitan primero las acciones de lectura y bajo riesgo; se amplía solo si las métricas se sostienen.
8. **Criterios de salida (propuestos, a acordar):** acciones no autorizadas = 0; datos de otro cliente expuestos = 0; pedidos duplicados = 0; cifras inventadas en revisión de muestra ≈ 0; escalamiento correcto en temas sensibles ≥ 99 %; tasa de resolución y satisfacción por encima del umbral del negocio.

---

## 8. Decisiones abiertas que cambian el diseño

1. **Escala esperada** (clientes concurrentes y mensajes por hora). Define si alcanza un equipo o hace falta más infraestructura.
2. **Dónde correrá en producción:** ¿servidor dedicado, VPS con GPU, o un equipo local? Y si se acepta un modelo en la nube como respaldo (implica enviar datos a un tercero).
3. **Riesgo tolerable por acción:** qué puede hacer el agente sin aprobación (montos, descuentos máximos, reembolsos).
4. **Qué es "ARM" y cuál es el CRM** (¿mismo sistema o dos?) y si tienen API estable, ambiente de pruebas y límites de tasa.
5. **Canal y sus reglas** (ventana de 24 h de WhatsApp, plantillas aprobadas, costos).
6. **Cumplimiento y datos:** país, normativa de datos personales aplicable, tiempo de retención.
7. **Atención humana:** horarios, quién recibe los *handoffs*, SLA de respuesta.
8. **Idiomas** y si hay clientes con textos largos, audios o imágenes frecuentes.

---

## 9. Límites de este análisis

- Es un análisis de diseño: no he medido latencia, capacidad ni calidad del modelo en tu máquina.
- Los escenarios de §3 salen de razonamiento sobre sistemas de este tipo, no de tus conversaciones reales; **al ver mensajes reales aparecerán casos nuevos**. Por eso el modo sombra (§7) es parte del diseño y no un extra.
- Las reglas del canal (WhatsApp) y del CRM/ARM están sin verificar hasta conocer cuáles son.
- Los hallazgos [V] provienen de la documentación oficial de Ollama, LangGraph y pgvector consultada en esta sesión; pueden cambiar con versiones nuevas.
