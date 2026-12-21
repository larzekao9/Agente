# Plan: atención humana, delivery y bandeja de conversaciones (ARM + agente)

Objetivo: cerrar el circuito entre el cliente, el agente y la persona del negocio:
1. Delivery después del pago: la persona cotiza con una nota y un tiempo estimado, el cliente acepta o
   prefiere recoger con un toque, y un pedido pagado puede pasar a recojo.
2. Bandeja de conversaciones en el ARM: la persona ve todas las conversaciones (Kapso o simulador),
   toma una, le escribe al cliente y la devuelve al agente, todo en vivo, sin refrescar.
3. La persona ve la revisión automática del comprobante antes de aprobarlo.

Repositorios:

| Repo | Ruta |
|---|---|
| ARM (TypeScript, Next.js, Drizzle) | `/Users/larzekao/Desktop/Trabajo/Agente + ARM` |
| Agente (Python 3.13, FastAPI) | `/Users/larzekao/Desktop/Trabajo/agente-nuevo-cerebro` |

**Requisito previo:** terminar y revisar `PLAN_OFERTAS_ARM_Y_AGENTE.md`. Este plan toca los mismos
archivos (contrato v1, `eventos-salida.ts`, `controllers/api-arm.ts`, `arm_events_router.py`).

---

## 1. Estado actual (verificado en el código)

### Comprobantes
- El agente registra el comprobante (`registrar_comprobante` → `registrarComprobante`, queda
  `por_validar`). El ARM calcula validaciones (`pagos.ts`: `legible`, `monto_ok`, `destinatario_ok`,
  `operacion_nueva`, `fecha_ok`) y las guarda en `comprobantes.validaciones` (jsonb).
- La persona aprueba o rechaza (`aprobarComprobante` / `rechazarComprobante`), el ARM emite
  `pago_aprobado` / `pago_rechazado` y el agente (`src/nova/channel/arm_events_router.py`) redacta el
  mensaje por código, lo encola en `outbox_messages` (ventana de 24 h y plantilla de respaldo) y lo
  anota en la memoria del tema (`record_arm_notice`).
- **No se encontró** en `views/` ni `controllers/` dónde el panel muestra `validaciones` a la persona.

### Delivery (`arm/src/models/pedidos/cotizaciones.ts`)
- Flujo: `pendiente_datos` → `pendiente` (tarea `cotizar_delivery`) → `cotizada` → el cliente elige
  `directo` (→ `aceptada`, tarea `pedir_delivery`) o `tienda` (→ `por_pagar` → `por_validar` →
  `aceptada`) → `pedida`. Estados válidos: `pendiente_datos, pendiente, cotizada, por_pagar,
  por_validar, aceptada, pedida, cancelada`.
- `cotizarEnvioDePedido(tenantId, codigo, {costoClienteBs, transportista, costoRealBs, usuario})`
  emite `envio_cotizado` con `{transportista, costoEnvioBs}`. No hay nota ni tiempo estimado.
  `cotizaciones_envio.nota` ya existe pero es la nota **del cliente**.
- El envío nunca cambia el total del pedido.
- `ubicacionDeTexto` (`packages/comun/src/ubicacion.ts`) ya convierte coordenadas y enlaces en un
  enlace de mapa.
- **No existe** forma de pasar un pedido **pagado** de delivery a recojo. `modificarPedido` solo
  sirve para pedidos sin pagar.
- Agente: el mensaje de `pago_aprobado` pide la ubicación si es delivery; la ubicación de WhatsApp
  llega como texto `[Ubicación] <nombre> (lat, lng)` (`kapso_parser.py` L211-223) y **depende de que
  Claude** llame `datos_de_envio`. El mensaje de `envio_cotizado` pregunta «¿Lo pagas directo al
  repartidor o prefieres pagarlo con nosotros?» sin botones ni opción de recoger.
- Los mensajes de eventos están en «tú» fijo y mezclan «dígamelo» (usted), sin usar
  `settings.agent_trato`.
- `EventType` del agente **no** incluye `tienda_actualizada` (que el ARM ya emite): se registra como
  `ignored` y no invalida la caché. Comprobar si el plan de ofertas añadió `ofertas_actualizadas`.

### Atención humana
- `pasar_a_persona` → `pedirPersona` crea la tarea `atencion_cliente` en el ARM; el agente marca la
  conversación `handoff` y calla (`security/handoff.py`). En el panel, «tomar» → `marcarAtencionTomada`
  → evento `atencion_tomada` → agente `mark_handoff_taken`; «atendido» → `atencion_finalizada` →
  `resume_conversation_from_handoff`. Sin tomar en 15 min, el agente vuelve solo
  (`maybe_release_stale_handoff`).
- **No hay** dónde leer la conversación ni escribirle al cliente. Las conversaciones viven en la base
  del agente (`conversations`, `inbox_messages`, `outbox_messages`). El simulador tiene
  `POST /sim/handoff/reply`, pero solo escribe en `sim_messages`: no pasa por `outbox_messages` y el
  agente no lo ve en su transcript.
- El transcript del agente (`context/transcript.py`) une `inbox_messages` (user) y
  `outbox_messages` (assistant).

### Panel en vivo (ya existe)
- `arm/drizzle/0020_cambios_en_vivo.sql`: trigger `cambios_en_vivo` → `pg_notify('arm_cambios', tenant_id)`
  sobre una lista fija de tablas. `GET /api/panel/en-vivo` (SSE) y `views/panel/en-vivo.tsx`
  (`router.refresh()` con espera si la persona está escribiendo), montado en `views/panel/ui.tsx`.
- Las tablas nuevas deben añadirse al trigger con una migración.

### Comunicación entre sistemas
- Agente → ARM: API v1 (`/api/arm/v1/<operacion>`, credencial por negocio, idempotencia en escrituras).
- ARM → agente: eventos firmados a `destinos_eventos_arm.url` con HMAC
  (`firmarEvento(secreto, timestamp, cuerpo)` = `sha256=` + HMAC-SHA256 de `"<timestamp>.<cuerpo>"`;
  cabeceras `x-arm-signature`, `x-arm-timestamp`, `x-arm-delivery-id`). El agente verifica con
  `verify_arm_event_signature` y `ARM_EVENTS_SECRET`.

---

## 2. Decisiones de diseño (obligatorias)

- **D1. Lo que el cliente recibe sobre pagos y delivery lo redacta el código**, nunca el modelo, con
  los datos del evento. El modelo solo conversa alrededor.
- **D2. Trato configurable:** todos los mensajes de eventos tienen versión «usted» y «tú» según
  `settings_for_tenant(...).agent_trato`.
- **D3. Decisiones del cliente con botones de ids estructurados** (no texto libre):
  `envio:directo:<CODIGO>`, `envio:tienda:<CODIGO>`, `envio:recoger:<CODIGO>`. El código los ejecuta
  antes de llamar a Claude. Si el cliente escribe en palabras («mejor lo recojo»), Claude usa las
  herramientas.
- **D4. Pasar a recojo un pedido pagado** solo antes de que el delivery esté `pedida`. Nunca cambia
  montos del pedido. Cancela la cotización (estado nuevo `rechazada`), cierra las tareas de delivery
  abiertas y deja el pedido como recojo con la entrega en el estado de recojo que use hoy la máquina de
  estados (`pedidos/estados.ts`, `transicionarPedido`).
  Según el estado de la cotización:
  - `pendiente_datos`, `pendiente`, `cotizada`, `por_pagar`, o `aceptada` con modalidad `directo`:
    se pasa a recojo **automáticamente** (no hay dinero del envío en la tienda).
  - `por_validar`, o `aceptada` con modalidad `tienda` (el cliente ya pagó o mandó comprobante del
    envío): **no** se pasa sola. Se crea una tarea `atencion_cliente` con el detalle «El cliente
    prefiere recoger; ya pagó el envío: devolver Bs X» y el resultado es `requiere_persona`. Una
    persona decide y, si corresponde, registra el reembolso del envío.
  - El agente nunca rebaja el costo del envío. Si el cliente dice que es caro, ofrece recoger sin costo
    o pasar con una persona.
- **D5. La bandeja vive en el ARM; los mensajes viven en el agente.** El ARM guarda solo un resumen
  por conversación (para la lista y el aviso en vivo) y pide los mensajes al agente por HTTP firmado.
  El ARM no importa código del agente.
- **D6. Lo que escribe una persona sale por el outbox del agente** (mismo canal, Kapso o simulador),
  queda en el transcript marcado como persona y respeta la ventana de 24 h. Con la ventana cerrada no
  se manda texto libre: la bandeja lo indica.
- **D7. Una conversación tomada por una persona no la contesta el agente** hasta que la persona la
  devuelva. No hay liberación automática de una conversación tomada.
- **D8. Seguridad ARM → agente:** HMAC con el mismo secreto de `destinos_eventos_arm`, ventana de 5
  minutos, tenant en cabecera y verificado contra la conversación. Firma sobre
  `"<timestamp>.<MÉTODO> <ruta con query>\n<cuerpo>"`.
- **D9. Privacidad:** la vista previa que se guarda en el ARM pasa por enmascarado de datos personales
  y se corta a 120 caracteres. El detalle completo se lee del agente y no se guarda en el ARM.
- **D10. El aviso agente → ARM nunca bloquea un turno:** se hace en segundo plano, con timeout de 3 s, y
  si falla solo se registra.

---

## 3. Fase A — Delivery completo

### ARM
- **A1. Migración** (siguiente número libre en `arm/drizzle/`):
  `cotizaciones_envio` + `nota_tienda text` (≤ 300) + `tiempo_estimado text` (≤ 60) y ampliar el CHECK
  de estado con `rechazada`. Ajustar `schema.ts`.
- **A2. Cotizar con nota y tiempo:** `cotizarEnvioDePedido` acepta `notaTienda?` y
  `tiempoEstimado?` (limpiados con `limpiar`), los guarda y los pone en `datos` del evento
  `envio_cotizado` (`notaTienda`, `tiempoEstimado`). Formulario del panel (`controllers/panel.ts` L185
  y su vista): dos campos opcionales con ejemplo «Sale en unos 15 minutos». Mostrar la ubicación del
  cliente como enlace de mapa clicable en la tarea `cotizar_delivery`.
- **A3. Pasar a recojo:** `pasarARecojo(tenantId, {pedidoCodigo, resourceId?, usuario, origen: "cliente" | "panel"})`
  en `models/pedidos/cotizaciones.ts`, exportada por `models/pedidos/index.ts`. Aplica D4 en una
  transacción, con auditoría `delivery_pasado_a_recojo`, y emite `envio_rechazado` con
  `{origen}`. Resultados tipados: `ok` | `no_existe` | `ya_pedido` | `no_es_delivery` |
  `requiere_persona` (envío ya pagado o en validación: crea la tarea de D4 y no cambia nada más).
- **A4. API v1:** operación de escritura `pasarARecojo` (`{resourceId, pedidoCodigo?}`, idempotente) en
  `packages/contrato/src/api-v1.ts` y `controllers/api-arm.ts`. Regenerar el JSON Schema
  (`npm run contrato:schema`) y copiarlo al agente (`contracts/arm-api-v1.schema.json`).
- **A5. Panel:** botón «Pasar a recojo» en el detalle del pedido mientras el delivery no esté `pedida`.
- **A6. Eventos:** añadir `envio_rechazado` a `TIPOS_EVENTO`.

### Agente
- **G-A1. Contrato:** sincronizar `schemas.py` (`datamodel-codegen` o a mano manteniendo
  `extra="forbid"`); `client.py`: `switch_to_pickup(tenant_id, resource_id, pedido_codigo, kapso_message_id, step)`
  y añadirla al `Protocol` `OrderSystem`.
- **G-A2. Eventos (`arm_events_router.py`):**
  - Añadir `envio_rechazado`, `tienda_actualizada` (y `ofertas_actualizadas` si falta) a `EventType`.
    Los dos últimos solo invalidan la caché; no mandan mensaje.
  - `compose_event_message(event, trato)` con D2 para **todos** los tipos.
  - `envio_cotizado` devuelve un mensaje con botones (modo `buttons`): texto «El envío de su pedido
    P-0012 cuesta Bs 15,00 con Moto Express. Sale en unos 15 minutos. <nota de la tienda> ¿Le parece
    bien? Puede pagarlo al repartidor o a la tienda, o si prefiere lo recoge en la tienda sin costo.» y
    botones `envio:directo:P-0012` «Pago al repartidor», `envio:tienda:P-0012` «Pago a la tienda»,
    `envio:recoger:P-0012` «Prefiero recoger» (títulos ≤ 20 letras).
  - `envio_rechazado`: «Listo, su pedido P-0012 queda para recoger en la tienda. Le avisamos cuando
    esté listo.»
  - Plantillas de respaldo: añadir `envio_rechazado` a `TEMPLATE_BY_EVENT` (dejar anotado que hay que
    aprobarla en Meta/Kapso).
- **G-A3. Botones por código (D3):**
  - `turn_service.py`: pasar el `button_reply_id` también a `turno_con_herramientas` (hoy solo llega
    al cerebro anterior).
  - `cerebro.py`: si el id empieza por `envio:`, ejecutar sin Claude: `directo`/`tienda` →
    `choose_shipping_payment`; `recoger` → `switch_to_pickup`. Respuesta redactada por código con el
    resultado del ARM (en `tienda`, decir cómo pagar el envío con `vistas.formas_de_pago`). Errores del
    ARM (`no_cotizada`, `ya_pedido`…) → mensaje claro y oferta de una persona.
  - Herramienta nueva `pasar_a_recojo` (`{codigo?}`) para cuando el cliente lo dice en palabras.
- **G-A4. Ubicación por código:** si el mensaje es una ubicación (`message_type == "location"`, pasar
  la marca desde `turn_service`) o el texto trae un enlace de mapa, llamar primero
  `register_delivery_data` con ese texto. Si el ARM lo acepta, el cerebro responde con lo que devolvió
  (sin depender de Claude); si responde que no hay delivery pendiente, sigue el turno normal.

### Pruebas Fase A
- ARM: ampliar `scripts/prueba-delivery.ts`: cotizar con nota y tiempo (evento con los datos);
  `pasarARecojo` desde `cotizada`, `pendiente`, `pendiente_datos`, `por_pagar` y `aceptada` directo;
  `requiere_persona` (con tarea creada y sin cambios) desde `por_validar` y `aceptada` tienda;
  rechazo si ya `pedida`; tareas
  cerradas; montos intactos; evento `envio_rechazado`; idempotencia de la operación v1.
- Agente `tests/test_eventos_delivery.py`: mensajes en usted y tú para todos los eventos;
  `envio_cotizado` con botones y títulos ≤ 20; los tres botones ejecutan la operación correcta sin
  llamar a Claude; error del ARM → mensaje claro; ubicación registrada por código; ubicación sin delivery
  pendiente → turno normal; `tienda_actualizada` invalida caché y no manda mensaje.

---

## 4. Fase B — Bandeja de conversaciones

### Agente
- **G-B1. Migración `016_human_inbox.py`:** `outbox_messages` + `author_role TEXT NOT NULL DEFAULT
  'agent'` (`agent | human | system`) y `author_name TEXT`. Los mensajes de eventos se encolan con
  `system`. `enqueue_outbox_message` acepta `author_role` y `author_name`.
- **G-B2. Transcript:** en `context/transcript.py`, los mensajes `human` entran como assistant con el
  prefijo «[Persona del equipo] » para que el cerebro sepa quién lo dijo.
- **G-B3. API firmada para el ARM:** `src/nova/channel/arm_inbox_router.py`, prefijo `/arm/bandeja`,
  verificación D8 (reutilizar `verify_arm_event_signature` o una variante con método y ruta):
  - `GET /conversaciones?estado=&q=&limite=50`: id, `resourceId`, nombre, estado
    (`agente | pide_persona | tomada`), quién la tomó, último mensaje (texto corto), `ultimoEn`,
    `ventana24hAbierta`, motivo del pedido de persona.
  - `GET /conversaciones/{id}/mensajes?antes=&limite=100`: lista ordenada con `autor`
    (`cliente | agente | persona | sistema`), tipo, texto, fecha, estado de envío; las imágenes como
    `[foto]` con un id para `GET /media/{id}` (firmado, devuelve los bytes).
  - `POST /conversaciones/{id}/tomar` `{usuario}` → `mark_handoff_taken`.
  - `POST /conversaciones/{id}/devolver` `{usuario}` → `resume_conversation_from_handoff`.
  - `POST /conversaciones/{id}/responder` `{texto (1-4000), usuario, idempotencia}` → si no está
    tomada, la toma; si la ventana de 24 h está cerrada → `409 ventana_cerrada`; encola con
    `author_role="human"` y despacha en segundo plano (`dispatch_outbox_batch`).
  - Siempre filtrar por el tenant de la cabecera.
- **G-B4. Silencio (D7):** revisar `turn_service.py` / `security/handoff.py` para que una conversación
  `tomada` nunca reciba respuesta del agente ni se libere sola.
- **G-B5. Aviso agente → ARM (D10):** `client.py::notify_conversation(...)` → operación v1
  `avisarConversacion`. Llamarla en segundo plano tras: mensaje entrante guardado, respuesta del agente
  encolada, evento del ARM encolado, mensaje de persona encolado, cambio de estado (handoff, tomada,
  devuelta). Datos: `conversacionId`, `resourceId`, nombre, estado, `ultimoAutor`, `vistaPrevia`
  (enmascarada con `mask_pii`, ≤ 120), `ultimoEn`, `pidePersona`, `motivo`.
- **G-B6. Simulador:** `POST /sim/handoff/reply` pasa a usar el mismo camino que G-B3 `responder`
  (outbox), para que lo probado en el simulador sea lo mismo que en producción.

### ARM
- **B1. Migración:** tabla `conversaciones_canal` (`tenant_id`, `conversacion_id` text, `resource_id`,
  `nombre`, `estado`, `tomada_por`, `ultimo_autor`, `vista_previa` ≤ 120, `ultimo_en`, `pide_persona`
  bool, `motivo`, `no_leidos` int default 0, `actualizado`; PK `(tenant_id, conversacion_id)`). Añadirla
  al trigger `cambios_en_vivo` en la misma migración. `destinos_eventos_arm` + `url_api text` nullable
  (si es null, usar el origen de `url`).
- **B2. Modelo** `arm/src/models/atencion.ts` (escritor único de `conversaciones_canal`): `avisarConversacion`
  (upsert; suma `no_leidos` cuando el autor es el cliente), `marcarLeida`, `listarConversaciones`.
- **B3. Operación v1** `avisarConversacion` (escritura idempotente) en el contrato y `api-arm.ts`.
- **B4. Cliente del agente** `arm/src/services/agente.ts`: llamadas firmadas (D8) a G-B3 con timeout
  de 5 s y errores tipados (`agente_no_disponible`, `ventana_cerrada`, `no_existe`).
- **B5. Controlador** `controllers/conversaciones.ts`: lista, detalle (mensajes del agente + pedidos y
  tareas del cliente desde el ARM), tomar, devolver, responder. Al tomar o devolver, cerrar o marcar
  también la tarea `atencion_cliente` abierta de ese cliente (`marcarAtencionTomada` /
  `marcarAtencionAtendida`).
- **B6. Pantallas** (vistas sin BD):
  - `/panel/conversaciones`: filtros «Piden persona» (arriba, resaltadas), «Tomadas por mí», «Todas»
    y búsqueda; cada fila con nombre, vista previa, hora relativa, estado y no leídos. Insignia con el
    número de pedidos de persona en el menú (`views/panel/ui.tsx`).
  - `/panel/conversaciones/[id]`: burbujas por autor (cliente, agente, persona, sistema) con colores
    distintos; caja de texto (Enter envía, Shift+Enter salto de línea) que no se borra con el
    `router.refresh()` en vivo; botones «Tomar» y «Devolver al agente»; aviso si la ventana de 24 h
    está cerrada; panel lateral con el cliente, sus pedidos abiertos (enlace a `/panel/pedidos/[codigo]`)
    y tareas; foto con vista previa vía `GET /media/{id}`.
  - Desde una tarea `atencion_cliente` (donde se muestren hoy), enlace «Abrir conversación».
- **B7. Permiso** `conversaciones` en `controllers/permisos.ts`.

### Pruebas Fase B
- Agente `tests/test_bandeja_arm.py`: firma válida, inválida, vencida y de otro tenant; lista y
  mensajes con autores correctos; responder encola con `human` y lo envía; `409` con ventana cerrada;
  tomar → el agente no responde a un mensaje nuevo; devolver → vuelve a responder; el transcript incluye
  el mensaje de persona con el prefijo; `notify_conversation` falla sin romper el turno; vista previa
  enmascarada.
- ARM `scripts/prueba-bandeja.ts` (+ `npm run prueba:bandeja`, añadir a `npm run pruebas`):
  `avisarConversacion` idempotente y no leídos; otro negocio no ve la conversación; el trigger avisa por
  `pg_notify`; servicio del agente simulado (servidor HTTP local en la prueba) para lista, detalle,
  responder y error `agente_no_disponible`; tomar y devolver sincronizan la tarea `atencion_cliente`;
  permisos.

---

## 5. Fase C — Revisión del comprobante visible

- **C1.** En el detalle del pedido y en la cola de comprobantes del panel, junto a la imagen, mostrar
  `comprobantes.validaciones`: monto leído vs. esperado, cuenta destino, número de operación (nuevo o
  repetido) y fecha, con ✓ / ✗ y lo que leyó el modelo de visión (`extraido`).
- **C2.** Si algún chequeo falla, «Aprobar» pide una confirmación extra con el motivo.
- **C3.** Prueba en la suite de pagos: las validaciones llegan a la vista (función del controlador).

---

## 6. Orden y despliegue

1. Fase A (ARM → agente), Fase B (agente → ARM → pantallas), Fase C.
2. Desplegar el agente antes que el ARM (los campos y eventos nuevos son opcionales para él).

## 7. Criterios de aceptación

- Pago aprobado de un pedido con delivery → el cliente manda la ubicación → aparece la tarea con el
  mapa → la persona cotiza con «Sale en unos 15 minutos» → el cliente recibe precio, tiempo, nota y tres
  botones → «Prefiero recoger» deja el pedido como recojo sin tocar montos y el cliente recibe la
  confirmación. Todo sin refrescar el panel.
- El cliente pide una persona → la conversación sube a «Piden persona» al instante → la persona la abre,
  ve todo el historial, la toma, escribe y el cliente lo recibe por el mismo canal (Kapso o simulador) →
  el agente no interviene → la persona la devuelve y el agente sigue con el contexto de lo que dijo la
  persona.
- **ARM en verde:** `npx tsc --noEmit`, `npm run prueba:modulos -- --estricto`, `npm run prueba:delivery`,
  `npm run prueba:bandeja`, `npm run prueba:api-arm`, `npm run pruebas`, `npm --prefix arm run build`.
- **Agente en verde:** `.venv/bin/ruff check src tests`, `.venv/bin/ruff format --check src tests`,
  `.venv/bin/python -m pytest -q` (solo pueden fallar
  `test_hybrid_router_real_ollama_fallback_on_ambiguous_phrase` y
  `test_phase3_rag_recall_policy_50_abstention_and_versioned_cache`).
- Prueba manual por el simulador del agente con el ARM levantado y el negocio
  `casa-electro-andina-4215`.

## 8. Reglas de trabajo

- No hacer commits ni push en ningún repositorio.
- Si algún día se commitea: sin `Co-Authored-By` ni mención de ningún agente; autor `larzekao9`.
- Respetar el `CLAUDE.md` del ARM (módulos, puerta única, escritores únicos, vistas sin BD) y añadir al
  final una entrada «HECHO <fecha>: Atención humana, delivery y bandeja».
- No tocar el cerebro anterior del agente (`src/nova/orchestration/nodes/*`).
- Tests del agente sin modelos reales (dobles de `tests/test_agente_herramientas.py`).
- Pruebas con `casa-electro-andina-4215` o negocios aislados creados por la prueba, nunca con la
  ferretería.
- Textos al cliente en español de Bolivia, con el trato configurado.
