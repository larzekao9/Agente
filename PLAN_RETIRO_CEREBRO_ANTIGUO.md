# Plan técnico: retirar el cerebro antiguo (LangGraph)

Fecha: 2026-12-28 · Rama base: `feat/fusion-cerquita` en `e42f280` · Estado: **propuesta, nada implementado**

## 1. Resultado buscado

- Un solo cerebro: `nova.agente.cerebro.turno_con_herramientas`.
- Ningún import de `langgraph` ni tablas `checkpoint*`.
- Los modos de emergencia siguen funcionando, ahora por código.
- Salen 33 archivos y unas 10.000 líneas de `src/nova` (10.065 menos lo que se mueve).

**No cambia:** contrato del ARM, `arm/client.py`, `arm/schemas.py`, las 23 herramientas, el texto de `_REGLAS` ni la bandeja.

## 2. Línea base medida

| Medida | Valor |
|---|---|
| `pytest -m "not integration"` | 1258 pasan (base `fusion_test`) |
| `mypy src` | 2 errores previos: `agente/vistas.py:201`, `channel/arm_inbox_router.py:644` |
| Pruebas que llegan al grafo al ejecutarse | 98 casos, en 21 archivos |
| Archivos de prueba que importan código a retirar | 41 (199 de sus 281 funciones) |

**Ensayo ya hecho.** Se bloquearon en memoria los 29 módulos de la sección 4.1 y se dejaron solo los símbolos de la 4.2. `nova.main` importa bien. De las 522 pruebas en archivos sin dependencia pasan 518. Las 4 que fallan son `test_modos_de_emergencia_pasan_al_grafo_sin_bloquearse`: la Fase 2 las reemplaza.

## 3. Puntos de unión actuales

| Lugar | Qué usa | Qué pasa a hacer |
|---|---|---|
| `main.py`, `lifespan` | `preparar_memoria_del_grafo` | Se quita |
| `turn_service.py`, `_abrir_grafo` y llamada previa al turno | `open_postgres_graph` | Se quita |
| `turn_service.py`, rama `memory_turn.forget` | `checkpointer.adelete_thread` | Se quita; queda `forget_customer` |
| `turn_service.py`, `if turn_out is None` | `run_agent_turn` | `responder_sin_cerebro` (Fase 2) |
| `sim/repository.py`, reinicio del chat | `make_thread_id` y borrado de `checkpoint*` | Se quita el bloque |
| `memory/long_term.py`, `olvidar_conversacion` | Borrado de `checkpoint*` | Se quita el bloque en la Fase 6 |
| `ops/degradation.py` | `build_degraded_reply` | Se conserva y se reescriben los textos |

Hoy el grafo atiende en tres casos: configuración distinta de `herramientas` + `anthropic`, modo de emergencia y falta de clave del ARM o de identidad del cliente.

## 4. Inventario

### 4.1 Se borran enteros (29 archivos, unas 6.500 líneas)

- `orchestration/`: `graph`, `intents`, `router`, `state`, `subgraphs`, `nodes/{__init__,base,specialists,supervisor,turn,writer}`
- `execution/`: `attention_flow`, `brain`, `business`, `categories`, `chat_questions`, `order_state_machine`, `postsale_flow`, `pregunta_abierta`, `reply_review`, `rescate`, `scoped_arm`, `spelling`, `tool_registry`
- `context/`: `ingestion`, `prompts`, `rag`
- `memory/`: `replies`, `revision`

### 4.2 Se vacían y luego se borran (4 archivos)

| Origen | Símbolos vivos | Destino |
|---|---|---|
| `execution/commerce_flow.py` | `normalize`, `product_tokens`, `STOPWORDS`, `NUMBER_WORDS`, `CATALOG_RE`, `PURCHASE_RE` | `nova/texto.py` (nuevo) |
| `execution/commerce_flow.py` | `build_resource_id` | `nova/arm/identidad.py` (nuevo) |
| `execution/nlu_nlg.py` | `PERSON_RE` | `nova/texto.py` |
| `execution/nlu_nlg.py` | `numbers_in`, `_NUMBER_RE` | `execution/output_verifier.py`, donde ya vive `normalize_amount_str` |
| `execution/photo.py` | `PAYMENT_WORDS_RE` | `nova/texto.py` |
| `execution/arm_tools.py` | `ArmToolResult`, `tool_registrar_comprobante` | `agente/comprobante.py` (nuevo) |

`nova/texto.py` solo puede importar de la biblioteca estándar, para no crear ciclos.

### 4.3 Se recortan

| Archivo | Sale | Queda |
|---|---|---|
| `execution/receipt_extractor.py` | `OllamaVisionReceiptExtractor`, `ReceiptExtractor` | `ClaudeVisionReceiptExtractor` y los lectores de JSON |
| `context/transcript.py` | `recall`, `refers_back`, `customer_said`, `_BACK_REFERENCE_RE` | `load_transcript`, `PLACEHOLDERS` |
| `infra/models_gateway.py` | `HostedGateway`; chat de `OllamaGateway` | `AnthropicGateway` y `embed` de Ollama |
| `memory/rules.py`, `TOPIC_FIELDS` | `last_products`, `seen_products`, `saved_interest`, `ancla`, `alternatives` | `pending_cart`, `pending_action`, `topic_choices` (hace falta para elegir entre pedidos en pausa) |
| `config.py` | `agent_mode`, `model_provider`, `hosted_*`, `nova_model_brain`, `nova_degradation_mode`, `ollama_{chat,fallback,router,vision}_model`, `ollama_num_ctx`, `ollama_timeout_seconds` | `ollama_base_url`, `ollama_embedding_*`, `ollama_keep_alive`, `anthropic_*` |

`Settings` usa `extra="ignore"`: un `.env` con variables viejas sigue arrancando.

### 4.4 Base de datos

| Tablas | Estado |
|---|---|
| `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations` | 143 MB en `nova_whatsapp`; solo las usa el grafo |
| `knowledge_chunks`, `knowledge_documents`, `non_personal_cache` | 0 filas en `nova_whatsapp`; solo las usa `context/rag` e `ingestion` |

Se conservan `conversation_topics` y sus tablas: el cerebro nuevo guarda ahí el carrito.

## 5. Fases

Cada fase deja la rama verde y se puede revertir sola. Un commit por fase, solo con permiso del dueño.

### Fase 0 — Corregir antes de retirar

1. `agente/cerebro.py`: devolver `authorized_order_codes` con `t.pedido_creado`. Hoy `memory/store.py:252` guarda `codigos: []`, y `record_arm_notice` no encuentra el tema del pedido.
2. `.env.example`: `AGENT_MODE=` vacío impide arrancar. Poner `herramientas` (la variable desaparece en la Fase 5).
3. Prueba nueva: crear un pedido y comprobar que el evento `pedido_creado` lleva el código.

### Fase 1 — Mover las piezas compartidas

1. Crear los módulos de 4.2 y mover el código sin cambiarlo.
2. En los archivos de origen, reexportar desde el destino, para que el grafo siga vivo en esta fase.
3. Cambiar los imports en `agente/`, `channel/`, `context/transcript.py`, `memory/{turn,topics}.py`, `execution/choices.py`, `orchestration/turn_service.py` y `sim/router.py`.

**Aceptación:** 1258 pruebas pasan sin tocar ninguna. `agente/`, `channel/`, `memory/turn.py` y `memory/topics.py` ya no importan los 4 archivos de origen.

### Fase 2 — Reemplazar lo que solo hacía el grafo

**2.1 Emergencias.** Nueva `responder_sin_cerebro(modo, settings, motivo) -> dict` en `orchestration/sin_cerebro.py`. Devuelve las mismas claves que `turno_con_herramientas`.

| Modo | Conducta |
|---|---|
| `off` | Aviso de mantenimiento, sin pasar a persona |
| `human_only` | Aviso y `handoff_requested=True` |
| `no_llm` | Aviso y `handoff_requested=True`. El texto actual ofrece un menú 1, 2, 3 que ya nadie atendería: se quita |
| `read_only` | Atiende el cerebro nuevo sin escrituras (2.2) |
| Sin clave del ARM o sin identidad | Aviso y `handoff_requested=True`, motivo `sin_arm` |

Los textos respetan `agent_trato`.

**2.2 Solo lectura.** Añadir `solo_lectura: bool` a `Turno`:

- `ejecutar()` rechaza `_ESCRITURAS - {"pasar_a_persona"}` y también `armar_pedido`. El control va aquí y no solo en la lista `TOOLS`, porque `cobro.py` y los guiones llaman a `ejecutar` directamente.
- `_conversar` envía a Claude solo las herramientas permitidas.
- `_atender_boton_envio` y `_atender_ubicacion_delivery` llaman al ARM sin pasar por `ejecutar`: en solo lectura se saltan y el caso pasa a una persona.
- Un comprobante en solo lectura pasa a una persona; la foto queda guardada.
- `puede_atender` acepta `normal` y `read_only`.

**2.3 Avisos de memoria.** `TurnMemory.notice` solo lo leía el grafo. Se pasa a `turno_con_herramientas` como `aviso_memoria`:

| `kind` | Conducta |
|---|---|
| `erased`, `erase_ask`, `erase_no` | Respuesta fija por código, sin Claude |
| `paused`, `resumed`, `choose`, `repeat` | Línea en el bloque dinámico de `_sistema` |

Con `erase_ask` el cliente recibe la frase exacta «confirmo borrar mis datos». Esto cambia la regla actual, que pasa el caso a una persona: ver la decisión 2.

**Aceptación:** una prueba por modo; en `read_only`, un ARM falso registra 0 escrituras en texto, botón, ubicación y foto; una prueba por cada `kind`.

### Fase 3 — Desconectar el grafo

1. Aplicar los cambios de la sección 3 en `main.py`, `turn_service.py` y `sim/repository.py`.
2. Quitar `enable_rag` de `process_conversation_turn`. Ojo: también decide si se llama a `_related_past`; esa condición pasa a ser `settings.memoria_vectorial`. Las pruebas que inyectan un gateway falso empezarán a pedir vectores: fijar `MEMORIA_VECTORIAL=false` en `conftest.py`, salvo en `test_vectors_cache`. El otro uso está en `sim/router.py:409`.
3. Quitar `AGENT_MODE=actual` y `MODEL_PROVIDER=ollama` de `tests/conftest.py`.

**Aceptación:** `grep -rn "orchestration.graph" src` solo da resultados dentro de los archivos por borrar.

### Fase 4 — Pruebas y scripts

Regla: no se borra una prueba sin anotar si su comportamiento sigue existiendo. Si existe, se porta al cerebro nuevo.

| Grupo | Archivos | Acción |
|---|---|---|
| Seguridad | `test_phase6_redteam`, `test_phase7_evals_gate`, `test_phase7_chaos_integration` | **Portar primero** |
| Conducta que sigue | `test_task2_business_info`, `test_task3_receipts`, `test_handoff_resilience`, `test_arm_resilience`, `test_long_term`, `test_memory`, `test_topics` | Portar los casos que usan el grafo |
| Mixtos | `test_arm_adapter_unit`, `test_choices`, `test_chat_fixes`, `test_fotos_nuevo_cerebro`, `test_turn_limits`, `test_vectors_cache`, `test_auditoria_fusion`, `test_phase2_unit`, `test_phase4_unit`, `test_small_fixes`, `test_fase3_turno` | Quitar solo los casos del cerebro antiguo |
| Solo cerebro antiguo | `test_brain`, `test_specialists`, `test_subgraphs`, `test_specialist_permissions`, `test_postsale_flow`, `test_rescate`, `test_fixed_answers`, `test_explicit_confirm`, `test_conversation_memory`, `test_categories`, `test_qa_fixes`, `test_phase3_unit`, `test_phase3_integration`, `test_business_settings`, `test_task1_attention`, `test_task4_conversation`, `test_task7_read_only`, `test_task8_ai_drafting` | Borrar tras revisar cada caso |

`test_commerce_flow`, `test_arm_e2e_integration` y `test_phase2_integration` se revisan caso por caso.

- **CI:** `.github/workflows/ci.yml` ejecuta `test_phase7_evals_gate.py` como puerta de salida con 60 casos o más. Debe conservar al menos 60, ahora contra el cerebro nuevo.
- **Scripts:** borrar `eval_conversations.py`, `eval_memory.py` y `medir_atencion.py`. `scripts/bateria/` y `scripts/aguante/` los cubren.

### Fase 5 — Borrar

1. Borrar los 29 archivos de 4.1 y los 4 de 4.2; quitar las reexportaciones.
2. Aplicar los recortes de 4.3.
3. `infra/models_gateway.py`: `AnthropicGateway` hereda hoy de `OllamaGateway`. Separar `embed` en `OllamaEmbeddings` y usarlo por composición. Conservar `chat()`: lo usa `channel/seguimiento.py`.
4. `main.py`: quitar los controles de `AGENT_MODE` y `MODEL_PROVIDER`; exigir `ANTHROPIC_API_KEY` fuera de desarrollo.
5. `uv remove langgraph langgraph-checkpoint-postgres`. Comprobar que `psycopg[binary,pool]` sigue declarado: el pool lo necesita.
6. Actualizar `README.md`, `.env.example`, `agente/__init__.py` y la descripción de `pyproject.toml`.

**Aceptación:** esto no devuelve nada:

    grep -rnE "langgraph|run_agent_turn|commerce_flow|nlu_nlg|AGENT_MODE" src tests scripts README.md .env.example pyproject.toml

### Fase 6 — Base de datos

**Pendiente: no está en la rama.** El 2026-12-29 se sacó de `migrations/versions/` por dos motivos:

- `alembic upgrade head` la habría aplicado en el primer despliegue, sin esperar la semana.
- El número 017 ya lo usa `017_handoff_clock` en las ramas del Sprint 3, que llegan hasta la 024.

La migración ya escrita está en `../respaldo-retiro/retire_old_brain.py.pendiente`. Al aplicarla, ponerle el número siguiente al último de la rama y corregir `revision` y `down_revision`. Hace `DROP TABLE IF EXISTS` de las 7 tablas de 4.4. Después se quita el borrado de `checkpoint*` en `memory/long_term.py`.

- **No se puede deshacer:** el historial interno del grafo se pierde. La charla, los pedidos y los recuerdos no están ahí.
- Va **después** de desplegar la Fase 5: una versión anterior volvería a crear las tablas al arrancar.
- Antes, copia: `pg_dump -t 'checkpoint*' -t 'knowledge_*' -t non_personal_cache`.

## 6. Verificación en cada fase

    export DATABASE_URL=postgresql://larzekao@localhost:5432/fusion_test
    uv run ruff check src tests && uv run ruff format --check src tests
    uv run mypy src
    uv run pytest -m "not integration" -q
    git diff e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts

`DATABASE_URL` es obligatoria: sin ella las pruebas usan `nova_whatsapp`, y ahí la batería se quedó colgada al medir esta línea base.

Al terminar la Fase 3 y la Fase 5: `scripts/aguante` completo (carga 30 y 100, y los 8 simulacros), con 0 pedidos duplicados y 0 mensajes `pending`. Antes de producción: `scripts/bateria/clientes_reales.py`, que gasta API real.

## 7. Riesgos

| Riesgo | Control |
|---|---|
| `read_only` deja pasar una escritura | Bloqueo en `ejecutar` y en los dos atajos; prueba con ARM falso |
| Se pierde cobertura de seguridad al borrar pruebas | Portar ese grupo antes de borrar |
| Un carrito guardado por el cerebro antiguo | `turno_con_herramientas` ya descarta el que no trae `total_bs`; conservar esa guarda |
| Probar en local sin pagar API | Funciona con Ollama en una prueba corta: decisión 1 |
| Volver atrás tras la Fase 6 | Revertir el código y arrancar: el grafo recrea sus tablas, vacías |

## 8. Decisiones del dueño

1. **Pruebas locales con `qwen3:8b`.** El cerebro nuevo solo habla la API de Anthropic, pero Ollama 0.40.26 la acepta. Probado el 2026-12-28: con las 23 herramientas y una pregunta simple, `qwen3:8b` pidió `ver_categoria` bien, en 9,5 s. Ajustes: `ANTHROPIC_BASE_URL=http://localhost:11434`, `ANTHROPIC_MODEL=qwen3:8b`, `ANTHROPIC_API_KEY=ollama`, `ANTHROPIC_MODEL_RESPALDO=` vacío y `ANTHROPIC_TIMEOUT_SECONDS=60`. Falta probar una compra completa con todas las reglas, el tamaño de contexto de Ollama, `TURN_TIMEOUT_SECONDS` (45 s no alcanza para varias vueltas) y las fotos, que `qwen3:8b` no lee. **Recomendación:** usarlo en local y hacer esa prueba en la Fase 0.
2. **Borrado de datos por el cliente.** Automático con la frase de confirmación, o siempre por una persona. **Recomendación:** automático, porque el código ya existe.
3. **Cuándo aplicar la Fase 6.** **Recomendación:** una semana después de que la Fase 5 esté en producción.
