# Plan de implementación: simulador de chat tipo WhatsApp para Nova

Estado: implementado (Fases 1 a 5 completas y verificadas). Fecha: 2026-12-10.

## 1. Objetivo

Construir una pantalla web que se comporte como un chat de WhatsApp para poder probar a Nova de extremo a extremo sin Kapso ni un teléfono real. Debe cubrir las funciones de un chat de WhatsApp que Nova entiende o envía, y permitir copiar y pegar texto, imágenes y archivos en la barra de escritura.

No es un producto para clientes. Es una herramienta de desarrollo y de pruebas.

## 2. Principio de diseño

El simulador hace de Kapso falso y no modifica el núcleo de Nova.

```
Navegador (UI tipo WhatsApp)
   │ 1. el cliente "escribe"           POST /sim/send
   ▼
Simulador firma el payload (HMAC)  →   POST /webhooks/kapso   (webhook real, sin cambios)
   ▼
Nova: inbox → grafo → outbox → KapsoAdapter
   ▼
KapsoAdapter envía a KAPSO_API_BASE_URL = http://localhost:8000/sim/kapso   (API falsa)
   ▼
El simulador guarda el mensaje y lo empuja al navegador por SSE
```

Ventaja: se ejercitan la firma, la idempotencia, la bandeja de entrada, la ventana de 24 h y el outbox reales. Solo se sustituyen Kapso y el teléfono.

## 3. Alcance

### 3.1 Funciones del chat

| Función | Cómo se simula | Soporte actual en Nova |
|---|---|---|
| Texto, burbujas entrante y saliente | UI + `send_text` | Existe |
| Ticks (enviado, entregado, leído) | La API falsa devuelve estados y el UI los anima | Solo simulador |
| Hora y separadores de día | UI | — |
| Botones de respuesta (máx. 3) | Se muestran bajo la burbuja; al pulsar se envía `button_reply` | Existe |
| Listas interactivas | Igual que los botones, con `list_reply` | El parser acepta `list_reply`; falta enviarlas |
| Imágenes (comprobantes) | Subir, arrastrar o pegar; `media_url` apunta a `/sim/media/{id}` | Existe |
| Audio / nota de voz | Grabar con `MediaRecorder` o subir archivo | Existe |
| Documentos (PDF) | Selector de archivo, arrastrar o pegar | Existe |
| Stickers | Pequeña galería de webp | Existe |
| Plantillas (fuera de ventana) | Burbuja "Plantilla: nombre" | `send_template` existe |
| Ventana de 24 h | Control que fija la hora del último mensaje del cliente; con la ventana cerrada la API falsa responde `131047` | `window_policy` existe |
| Responder a un mensaje (cita) | Campo `context.id` en el payload | Falta en el parser |
| Reacciones con emoji | Evento `reaction` | Falta; hoy se ignoraría |
| "Escribiendo…" | Indicador mientras el turno está en curso | Solo UI |
| Eliminar mensaje | Se marca "Se eliminó este mensaje" | Solo UI |
| Ubicación y contactos | Payload `location` / `contacts` | El parser los marca como `unknown` |
| Varios chats | Lista lateral con varios clientes simulados | La identidad ya soporta teléfono y `business_scoped_user_id` |
| Duplicados y ráfagas | Botón "reenviar con la misma idempotency-key" y envío rápido de varios mensajes | Prueba la idempotencia y la agrupación |
| Intervención humana | Pestaña de agente humano que escribe en el mismo hilo | `security/handoff.py` |

### 3.2 Barra de escritura: copiar y pegar

**Texto**
- `<textarea>` que crece hasta unas 6 líneas. `Enter` envía; `Shift+Enter` hace salto de línea.
- Pegado como texto plano, sin HTML del portapapeles. Se conservan saltos de línea y emojis.
- Límite de 4.096 caracteres con contador cuando quedan pocos.
- Las burbujas permiten seleccionar texto y tienen la opción "Copiar".
- Formato visual de WhatsApp (`*negrita*`, `_cursiva_`, `~tachado~`, `` `código` ``): se muestra en la burbuja, pero el texto se envía tal cual.

**Archivos desde el portapapeles**
- Un evento `paste` detecta capturas o imágenes (`Cmd+V` tras `Cmd+Shift+4`) y abre una vista previa con pie de foto opcional. Se envía como mensaje `image`. Es la forma más rápida de probar comprobantes de pago.
- También se aceptan archivos pegados desde Finder y arrastrados a la ventana (`drop`). Se envían como `document` o `audio` según el tipo.
- Un enlace pegado muestra una vista previa simple con el dominio.

**Límites**
- Imagen: 5 MB. Documento: 100 MB.
- Solo se aceptan los tipos que el parser de Nova entiende; para el resto, el simulador avisa y no envía.

### 3.3 Fuera de alcance
- Llamadas y videollamadas, estados, grupos, cifrado de extremo a extremo y sincronización multidispositivo.
- Cualquier uso con clientes reales.

## 4. Fases

| Fase | Contenido | Estimación | Criterio de aceptación |
|---|---|---|---|
| **1. Chat mínimo de ida y vuelta** | Router `/sim`: `GET /sim` (HTML), `POST /sim/send`, API falsa de Kapso, firma del payload con `KAPSO_WEBHOOK_SECRET`, flujo `GET /sim/stream` (SSE). Almacenamiento de mensajes en memoria o en tabla `sim_messages` (migración 008) | 1 a 1,5 días | Escribo "hola" y veo la respuesta de Nova en pantalla |
| **2. Apariencia, estados y barra de texto** | Burbujas, hora, separadores, ticks, "escribiendo…", lista de chats, selector de cliente, textarea con `Enter`/`Shift+Enter`, pegado de texto plano, copiar desde burbujas, panel de depuración con estado del pedido y `trace_id` | 1,5 días | La pantalla se ve y se comporta como un chat; el panel lateral muestra la traza del turno |
| **3. Contenido interactivo y adjuntos** | Botones y listas; imagen, audio, PDF y sticker; pegar y arrastrar archivos; vista previa con pie de foto; límites de tamaño | 2 días | Pego una captura de comprobante y la veo pasar a `en_revision` en `/panel/ui` |
| **4. Reglas de WhatsApp** | Control de la ventana de 24 h, plantillas, error `131047`, reenvío duplicado, ráfagas, fallo del webhook, reacciones, citas, ubicación y contacto (con cambios en el parser) | 1 día | Con la ventana cerrada, Nova responde con plantilla; un duplicado no genera dos respuestas |
| **5. Humano y escenarios guardados** | Pestaña de agente humano (handoff y silencio de Nova), escenarios reproducibles en JSON, prueba automática de un escenario con `pytest` + `httpx` | 1 día | Un escenario "compra completa con comprobante duplicado" corre con un botón y también en CI |

**Total estimado: 6,5 a 7 días** de una persona (estimación sin medir).

## 5. Decisiones técnicas

- **Interfaz:** una sola página HTML con JavaScript plano servida por FastAPI, como `panel_router.py` en `/panel/ui`. Sin dependencias nuevas.
- **Tiempo real:** SSE, porque solo hace falta el sentido servidor → navegador.
- **Ubicación en el código:** `src/nova/sim/` (router, API falsa, estado, HTML) y `tests/test_sim_*.py`.
- **Activación:** el router se registra solo si `NOVA_ENV=development`.
- **Fidelidad del payload:** se toma como base `channel/kapso_parser.py`. Los formatos de reacción, lista y ubicación son supuestos hasta contrastarlos con un webhook real de la sandbox de Kapso.

## 6. Seguridad

- El simulador solo existe en desarrollo, escucha solo en localhost y nunca usa el secreto de producción.
- Todo lo pegado o subido se trata como dato del cliente y pasa por los guardrails de Nova igual que un mensaje real. Así se puede probar la inyección de prompts pegando el texto en el chat.
- Los archivos subidos se guardan en el almacenamiento local de desarrollo y no salen del equipo.

## 7. Requisitos previos y riesgos

| Punto | Detalle | Acción |
|---|---|---|
| Base de datos | `.env` apunta a `nova_whatsapp` y `nova_whatsapp_test`, que no existen; hoy 12 de 104 pruebas fallan por eso | Crear ambas bases con pgvector y correr `alembic upgrade head` antes de la fase 1 |
| Ollama | Nova necesita `qwen3:8b` (instalado) para responder | Para pruebas rápidas, usar un gateway de modelos simulado |
| Formatos no confirmados | Reacciones, listas y ubicación no están verificados contra Kapso | Contrastar con la sandbox antes de darlos por buenos |
| Alcance creciente | Es fácil querer copiar toda la interfaz de WhatsApp | Mantener el alcance de la sección 3 y registrar lo demás como mejoras |

## 8. Criterio de cierre

El simulador está terminado cuando una persona puede, solo desde el navegador, recorrer el flujo completo (consulta, pedido, envío, comprobante pegado, aprobación humana en el panel) y obtener la misma conducta de Nova que con Kapso, con un escenario automatizado que lo verifique en CI.
