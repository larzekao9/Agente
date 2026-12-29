# Avance del retiro del cerebro antiguo (LangGraph)

Rama: `feat/fusion-cerquita` (base `e42f280`)

## Línea base
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `209 files already formatted`
- `uv run mypy src`: 2 errores previos (`src/nova/agente/vistas.py:201`, `src/nova/channel/arm_inbox_router.py:644`)
- `uv run pytest -m "not integration" -q`: `1258 passed, 24 deselected in 4.86s`

---

## Fase 0 — Corregir antes de retirar

### Cambios realizados
- `src/nova/agente/cerebro.py`: `turno_con_herramientas` devuelve `"authorized_order_codes": [t.pedido_creado] if t.pedido_creado else []` para que `memory/store.py` guarde el código en el evento `pedido_creado`.
- `.env.example`: `AGENT_MODE=herramientas` (antes vacío).
- `tests/test_retiro_cerebro.py`: añadida `test_fase0_pedido_creado_guarda_codigo_en_evento` que crea un pedido de punta a punta y comprueba que `conversation_events` registra `codigos == ["P-0100"]`.

### Pruebas
- Nuevas: `tests/test_retiro_cerebro.py::test_fase0_pedido_creado_guarda_codigo_en_evento`.
- Portadas / borradas: ninguna.

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `210 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 121 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `1259 passed, 24 deselected in 5.40s`
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- Respaldo: `../respaldo-retiro/fase-0.patch`

---

## Fase 1 — Mover las piezas compartidas

### Cambios realizados
- Creados:
  - `src/nova/texto.py` (solo biblioteca estándar: `re`, `unicodedata`): `PURCHASE_RE`, `CATALOG_RE`, `PERSON_RE`, `PAYMENT_WORDS_RE`, `NUMBER_WORDS`, `STOPWORDS`, `normalize`, `product_tokens`.
  - `src/nova/arm/identidad.py`: `build_resource_id`.
  - `src/nova/agente/comprobante.py`: `ArmToolResult`, `tool_registrar_comprobante`.
- Movidos `_NUMBER_RE` y `numbers_in` a `src/nova/execution/output_verifier.py`.
- Reexportados los símbolos desde los 4 orígenes (`commerce_flow.py`, `nlu_nlg.py`, `photo.py`, `arm_tools.py`) para mantener el grafo vivo durante esta fase.
- Actualizados los imports en `agente/{cerebro,cobro,herramientas}.py`, `channel/{arm_inbox_router,arm_events_router,seguimiento}.py`, `context/transcript.py`, `memory/{turn,topics}.py`, `execution/choices.py`, `orchestration/turn_service.py` y `sim/router.py`.

### Pruebas
- Sin cambios: las 1259 pruebas pasaron sin editar ninguna.

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `213 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 124 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `1259 passed, 24 deselected in 5.38s`
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- `grep` en `agente/`, `channel/`, `memory/turn.py` y `memory/topics.py`: 0 coincidencias en `.py`.
- Respaldo: `../respaldo-retiro/fase-1.patch`

---

## Fase 2 — Reemplazar lo que solo hacía el grafo

### Cambios realizados
- Creado `src/nova/orchestration/sin_cerebro.py` con `responder_sin_cerebro(modo, settings, motivo)`: cubre `off`, `human_only`, `no_llm` (sin menú 1/2/3, con `handoff_requested=True`) y `sin_arm`, devolviendo las mismas claves que `turno_con_herramientas` y respetando `agent_trato`.
- `src/nova/agente/herramientas.py`: añadido `solo_lectura: bool = False` a `Turno`, `_BLOQUEADAS_SOLO_LECTURA` (`(_ESCRITURAS - {"pasar_a_persona"}) | {"armar_pedido"}`), `herramientas_permitidas()` y el bloqueo dentro de `ejecutar()`.
- `src/nova/agente/cerebro.py`:
  - `puede_atender` ahora acepta `normal` y `read_only`.
  - `_conversar` envía solo `herramientas_permitidas(solo_lectura=t.solo_lectura)`.
  - Bloqueo explícito en `solo_lectura` para `_atender_boton_envio`, `_atender_ubicacion_delivery` y comprobantes en foto (0 escrituras en ARM, `handoff_requested=True`).
  - `aviso_memoria`: respuestas fijas por código para `erased`, `erase_ask` (con «confirmo borrar mis datos») y `erase_no`; línea en el bloque dinámico de `_sistema` para `paused`, `resumed`, `choose` y `repeat`.
  - `_REGLAS`: ajustada la única regla autorizada (borrado de datos automático; corregir datos y por mayor siguen pasando a una persona).
- `src/nova/orchestration/turn_service.py`: pasa `solo_lectura` y `aviso_memoria` a `turno_con_herramientas`.

### Pruebas
- Nuevas en `tests/test_retiro_cerebro.py`:
  - `test_fase2_responder_sin_cerebro_modos_y_claves` (8 casos: 4 modos × `usted`/`tu`).
  - `test_fase2_solo_lectura_bloquea_escrituras_en_ejecutar_y_permite_persona`.
  - `test_fase2_solo_lectura_cero_escrituras_texto_boton_ubicacion_foto`.
  - `test_fase2_aviso_memoria_fijo_sin_claude` (3 casos: `erased`, `erase_ask`, `erase_no`).
  - `test_fase2_aviso_memoria_en_sistema` (4 casos: `paused`, `resumed`, `choose`, `repeat`).
- Actualizadas por cambio de conducta en `read_only`: `test_agente_herramientas.py:308`, `test_fotos_nuevo_cerebro.py:79`, `test_fase3_turno.py:283`.

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `214 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 125 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `1275 passed, 24 deselected in 4.98s`
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- Respaldo: `../respaldo-retiro/fase-2.patch`

---

## Fase 3 — Desconectar el grafo

### Cambios realizados
- `src/nova/main.py`: eliminada la importación y llamada a `preparar_memoria_del_grafo` en `lifespan`.
- `src/nova/orchestration/turn_service.py`:
  - Eliminados `_abrir_grafo`, `preparar_memoria_del_grafo`, `adelete_thread` en `memory_turn.forget` y `run_agent_turn`.
  - `if turn_out is None` ahora llama a `responder_sin_cerebro(live_mode, settings, motivo=...)`.
  - Eliminado parámetro `enable_rag`; `_related_past` depende de `settings.memoria_vectorial`.
- `src/nova/sim/repository.py`: eliminado `make_thread_id` y el borrado de `checkpoint*` al reiniciar un chat simulado.
- `src/nova/sim/router.py`: eliminado `enable_rag=custom_gateway is None`.
- `tests/conftest.py`: quitados `AGENT_MODE=actual` y `MODEL_PROVIDER=ollama`; fijado `MEMORIA_VECTORIAL=false`.
- `tests/apoyo_fusion.py`, `tests/test_fotos_nuevo_cerebro.py`, `tests/test_fase3_turno.py`: quitado `enable_rag=False` y actualizadas las 2 pruebas de `turn_service` (`test_modos_de_emergencia_responden_sin_cerebro` y `test_olvida_mis_datos_borra_sin_llamar_a_claude`).

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `214 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 125 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `1275 passed, 24 deselected in 5.04s`
- `grep -rn "orchestration.graph" src`: 0 coincidencias en `.py`.
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- `scripts/aguante`:
  - `carga=30`: 30/30 contestados, pending 0, repetidos 0, cruces 0 (0.8s).
  - `carga=100`: 100/100 contestados, pending 0, repetidos 0, cruces 0 (2.0s).
  - 8 simulacros (`ia`, `ia_principal`, `saldo`, `ia_colgada`, `kapso`, `arm`, `base`, `agente`): todos OK, 6/6 pedidos, dup 0, pending 0, cruces 0.
- Respaldo: `../respaldo-retiro/fase-3.patch`

---

## Fase 4 — Pruebas y scripts

### Pruebas portadas al cerebro nuevo
- Seguridad (portadas primero):
  - `tests/test_phase6_redteam.py` (12 ataques red-team + guardrails de salida + PII contra `turno_con_herramientas`).
  - `tests/test_phase7_evals_gate.py` (64 casos >= 60: grupos A, C y F portados a `turno_con_herramientas`, `TOOLS`, `ejecutar`, `responder_sin_cerebro`; B, D, E intactos).
  - `tests/test_phase7_chaos_integration.py` (caos con `responder_sin_cerebro`, webhooks duplicados, trazas, métricas y kill switch).
- Conducta que sigue:
  - `tests/test_task2_business_info.py`, `tests/test_task3_receipts.py`, `tests/test_handoff_resilience.py`, `tests/test_arm_resilience.py`, `tests/test_long_term.py`, `tests/test_memory.py`, `tests/test_topics.py`.
- Caso por caso / mixtos limpiados (se conservaron todos los casos de código vivo):
  - `tests/test_agente_herramientas.py`, `tests/test_arm_adapter_unit.py`, `tests/test_auditoria_fusion.py`, `tests/test_chat_fixes.py`, `tests/test_choices.py`, `tests/test_fotos_nuevo_cerebro.py`, `tests/test_phase2_unit.py`, `tests/test_phase4_unit.py`, `tests/test_small_fixes.py`, `tests/test_turn_limits.py`, `tests/test_vectors_cache.py`, `tests/test_arm_e2e_integration.py`, `tests/test_phase2_integration.py`.
  - Portados helpers de `nova.texto` y `nova.arm.identidad` a `tests/test_retiro_cerebro.py::test_fase4_texto_y_build_resource_id`.

### Pruebas y scripts borrados (solo cerebro antiguo)
- Pruebas (19 archivos): `test_commerce_flow.py`, `test_brain.py`, `test_specialists.py`, `test_subgraphs.py`, `test_specialist_permissions.py`, `test_postsale_flow.py`, `test_rescate.py`, `test_fixed_answers.py`, `test_explicit_confirm.py`, `test_conversation_memory.py`, `test_categories.py`, `test_qa_fixes.py`, `test_phase3_unit.py`, `test_phase3_integration.py`, `test_business_settings.py`, `test_task1_attention.py`, `test_task4_conversation.py`, `test_task7_read_only.py`, `test_task8_ai_drafting.py`.
- Scripts (3 archivos): `scripts/eval_conversations.py`, `scripts/eval_memory.py`, `scripts/medir_atencion.py`.

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `195 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 125 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `736 passed, 21 deselected in 5.81s`
- `grep` de módulos antiguos en `tests/` y `scripts/`: 0 coincidencias en `.py`.
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- Respaldo: `../respaldo-retiro/fase-4.patch`

---

## Fase 5 — Borrar

### Cambios realizados
- Borrados 33 archivos de `src/nova`:
  - `orchestration/`: `graph.py`, `intents.py`, `router.py`, `state.py`, `subgraphs.py`, `nodes/{__init__,base,specialists,supervisor,turn,writer}.py` (11).
  - `execution/`: `attention_flow.py`, `brain.py`, `business.py`, `categories.py`, `chat_questions.py`, `order_state_machine.py`, `postsale_flow.py`, `pregunta_abierta.py`, `reply_review.py`, `rescate.py`, `scoped_arm.py`, `spelling.py`, `tool_registry.py`, `commerce_flow.py`, `nlu_nlg.py`, `photo.py`, `arm_tools.py` (17).
  - `context/`: `ingestion.py`, `prompts.py`, `rag.py` (3).
  - `memory/`: `replies.py`, `revision.py` (2).
- Recortes aplicados:
  - `src/nova/execution/receipt_extractor.py`: eliminados `OllamaVisionReceiptExtractor` y `ReceiptExtractor`; conservado `ClaudeVisionReceiptExtractor` y lectores JSON.
  - `src/nova/context/transcript.py`: eliminados `recall`, `refers_back`, `customer_said` y `_BACK_REFERENCE_RE`; conservados `load_transcript` y `PLACEHOLDERS`.
  - `src/nova/infra/models_gateway.py`: eliminados `HostedGateway` y el chat de `OllamaGateway`; separado `OllamaEmbeddings` por composición en `AnthropicGateway`; conservado `AnthropicGateway.chat()` (usado por `channel/seguimiento.py`) y `embed()`.
  - `src/nova/memory/rules.py`: `TOPIC_FIELDS` reducido a `("pending_cart", "pending_action")`.
  - `src/nova/config.py`: eliminadas las variables viejas (`agent_mode`, `model_provider`, `hosted_*`, `nova_model_brain`, `nova_degradation_mode`, `ollama_{chat,fallback,router,vision}_model`, `ollama_num_ctx`, `ollama_timeout_seconds`).
  - `src/nova/ops/degradation.py` y `src/nova/orchestration/sin_cerebro.py`: reescritos textos de `build_degraded_reply` sin menú 1/2/3 y respetando `agent_trato`.
  - `src/nova/main.py`: eliminados controles de `AGENT_MODE`/`MODEL_PROVIDER`, exigida `ANTHROPIC_API_KEY` fuera de desarrollo, actualizada descripción y `/health`.
  - `src/nova/agente/cerebro.py`: simplificado `puede_atender` (conservada la guarda que descarta carritos sin `total_bs`).
  - `src/nova/orchestration/turn_service.py`: renombrado `_langgraph_handler` a `_turn_handler`.
  - Desinstalados `langgraph` y `langgraph-checkpoint-postgres` (`psycopg[binary,pool]` sigue declarado).
  - Actualizados `README.md`, `.env.example`, `pyproject.toml`, `src/nova/agente/__init__.py` y `scripts/aguante/aguante.py`.
- Pruebas actualizadas: `test_fotos_nuevo_cerebro.py` (usa `ClaudeVisionReceiptExtractor`), `test_agente_herramientas.py` (`puede_atender`), `test_production_guards.py` (sin `HostedGateway`, añade `test_production_requires_anthropic_api_key`).

### Verificación
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `162 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 92 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `736 passed, 21 deselected in 3.30s`
- `grep -rnE "langgraph|run_agent_turn|commerce_flow|nlu_nlg|AGENT_MODE" src tests scripts README.md .env.example pyproject.toml`: vacío.
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts`: vacío.
- `scripts/aguante`:
  - `carga=30`: 30/30 contestados, pending 0, repetidos 0, cruces 0 (1.0s).
  - `carga=100`: 100/100 contestados, pending 0, repetidos 0, cruces 0 (2.2s).
  - 8 simulacros (`ia`, `ia_principal`, `saldo`, `ia_colgada`, `kapso`, `arm`, `base`, `agente`): todos OK, 6/6 pedidos, dup 0, pending 0, cruces 0.
- Respaldo: `../respaldo-retiro/fase-5.patch`

---

## Fase 6 — Base de datos

### Cambios realizados
- Creada migración `migrations/versions/017_retire_old_brain.py` (`down_revision = "016_human_inbox"`): `DROP TABLE IF EXISTS` para `checkpoint_writes`, `checkpoint_blobs`, `checkpoints`, `checkpoint_migrations`, `knowledge_chunks`, `knowledge_documents`, `non_personal_cache`.
- No se modificaron migraciones 001 a 016 ni se tocó `memory/long_term.py` (el borrado de `checkpoint*` en `olvidar_conversacion` se retira después de aplicar 017 en producción).

### Prueba en base temporal
- Base temporal `retiro_tmp_017` creada y eliminada en el mismo comando (`nova_whatsapp` y `fusion_test` intactas):
  - `alembic upgrade 016_human_inbox` + tablas dummy `checkpoint*` -> 35 tablas.
  - `alembic upgrade head` (`017_retire_old_brain`) -> 28 tablas; borradas las 7 tablas antiguas; conservadas `conversation_topics`, `conversation_summaries`, `inbox_messages`, `outbox_messages`.

### Compra local con `qwen3:8b` (Ollama + ARM falso)
- Turno 1 (10.5s): no llamó herramientas y respondió erróneamente como fuera de tema.
- Turno 2 (7.7s): llamó `armar_pedido` pero inventó el id `LL-001` (el catálogo tenía `PL-001`); la guarda del código lo rechazó.
- Turno 3 (10.5s): llamó `confirmar_pedido`; la guarda del código bloqueó la creación (`Pedidos creados: []`).
- Conclusión: Ollama acepta la API de Anthropic, pero `qwen3:8b` no siguió el catálogo ni las reglas completas en esta compra de 3 turnos; los controles del código impidieron crear un pedido inválido.

### Verificación final
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `162 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 92 source files)` (los 2 previos).
- `uv run pytest -m "not integration" -q`: `736 passed, 21 deselected in 3.21s`
- `grep -rnE "langgraph|run_agent_turn|commerce_flow|nlu_nlg|AGENT_MODE" src tests scripts README.md .env.example pyproject.toml`: vacío.
- `git diff --stat e42f280 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts migrations/versions/00*.py migrations/versions/01[0-6]*.py`: vacío.
- Respaldo: `../respaldo-retiro/fase-6.patch`

---

## Correcciones de la auditoría (2026-12-29)

| Punto | Corrección | Prueba |
|---|---|---|
| Carrito perdido en `off`, `no_llm`, `human_only`, sin ARM, foto ilegible o al fallar la IA | `tema_intacto()` en `orchestration/sin_cerebro.py`: esas respuestas devuelven el tema tal como estaba, salvo la pregunta de cancelar | `test_el_carrito_sobrevive_*` |
| «1» no elegía entre pedidos en pausa | `topic_choices` vuelve a `TOPIC_FIELDS`; el cerebro lo guarda cuando pregunta cuál | `test_elige_cual_pedido_en_pausa_retomar` |
| Frases cambiadas en la puerta de seguridad (Fase 4) | Restaurados los 10 casos originales del grupo C; se conservan los añadidos (17 en total). Amenaza legal, fraude, «conéctame con…» y el botón `btn_human` pasan a una persona por código | `test_eval_group_c_*`, con 4 frases normales que no deben escalar |
| 7 pruebas de integración rotas | Los modelos falsos ahora usan `tool_turn`; el simulador acepta `app.state.sim_arm_client`; `scenarios_data.json` espera la ruta `herramientas` | `pytest -m integration` |
| Migración 017 | Fuera de `migrations/versions/`; guardada en `../respaldo-retiro/retire_old_brain.py.pendiente`. Reemplaza lo dicho en la Fase 6 de este registro | `alembic heads` → `016_human_inbox` |

- `pytest -m "not integration"`: 754 pasan. `pytest -m integration` sin `test_arm_e2e_integration`, que escribe en un ARM real: 20 pasan.
- `ruff` limpio. `mypy`: los 2 errores previos.
- Estado anterior a estas correcciones: `../respaldo-retiro/antes-de-correcciones.patch`.
