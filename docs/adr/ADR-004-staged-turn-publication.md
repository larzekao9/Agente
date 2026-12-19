# ADR-004 — Publicación atómica de turnos por etapas

Estado: **Implementado; lint, formato, mypy, pruebas unitarias seguras y CI PostgreSQL/pgvector OK. Auditoría independiente y caos definitivo pendientes**.
Base inicial revisada: `e989b2f0cb0134f9434460d4288e8d84872a9dd8` (sobre propuesta `63231b2d6c5d3e15ac4e0467cf9b626f0623799d`).

## Hallazgos resueltos
- `turn_service.py`: el turno histórico abría una sola transacción envolviendo `AsyncPostgresSaver(conn)` y `process_conversation_inbox`, manteniendo la conexión abierta durante descargas, transcripción, embeddings, RAG, ARM y llamadas LLM.
- `context/vectors.py`: `index_conversation` y `search_conversation` llamaban a `gateway.embed(...)` dentro de la conexión de BD.
- `context/rag.py` y `orchestration/nodes/specialists.py`: `SelfCorrectiveRagService.answer` mantenía `rag_conn` abierta durante `embed()` y `chat()`.
- `memory/turn.py`: `load_memory` ejecutaba `forget_customer`, `apply_switch` y `record_clarification` antes del grafo.
- `orchestration/graph.py`: `ensure_checkpoint_schema` no instalaba los triggers `nova_stage_write_guard`, y `open_postgres_graph(..., conn=None)` ejecutaba `checkpointer.setup()` en cada turno.
- `orchestration/checkpoint_stage.py`: `publish_checkpoint_stage` no consumía el stage atómicamente; faltaban sweeper idempotente de stages abandonados e integración con privacidad/borrado.

## Decisión implementada
1. **Claim durable (Stage 1)**: `_claim_inbox` toma `turn_lock`, avanza `conversations.turn_generation`, registra `lease_expires_at` y fija `claim.message_ids` en una transacción corta confirmada.
2. **Preparación corta (Stage 2a / 2b)**:
   - Stage 2a valida `owns_live_claim`, toma el fence de privacidad, evalúa `maybe_release_stale_handoff` / `is_conversation_in_handoff` / `check_message_limit`, captura `privacy_version`, `forgotten_before`, `handoff_resumed_at`, memorias, resúmenes y `last_reply`, y confirma/cierra antes de cualquier I/O externo.
   - Stage 3a ejecuta descarga de medios y transcripción de audio sin transacción abierta.
   - Stage 2b ejecuta `ensure_checkpoint_schema` (fuera de transacción de turno, una vez por proceso, instalando triggers `nova_stage_write_guard` bajo advisory lock), lee `transcript`, llama `prepare_memory` (solo lectura, sin mutaciones) y registra el stage vía `prepare_checkpoint_stage(..., copy_canonical=not memory_turn.forget)`.
3. **Procesamiento externo (Stage 3b)**:
   - Sin transacción de turno abierta (`pg_stat_activity` verifica 0 sesiones `idle in transaction` durante espera externa).
   - `_related_past` usa `index_conversation_detached` y `search_conversation_detached` (embeddings fuera de BD).
   - `specialists.py` usa `SelfCorrectiveRagService.answer_detached` (embed y chat fuera de BD).
   - `open_postgres_graph(..., conn=None)` usa `AsyncPostgresSaver.from_conn_string` (autocommit) escribiendo exclusivamente al `thread_id` `nova-stage-<hex>` protegido por los triggers de migraciones 023–025.
4. **Publicación atómica (Stage 4)**:
   - Transacción corta acotada: `turn_lock` → `owns_live_claim` (`conversations FOR UPDATE` + `inbox_messages FOR UPDATE`, lote exacto y lease vigente con `clock_timestamp()`).
   - Verifica cambios concurrentes de `handoff` (`status == 'handoff'` o `handoff_resumed_at` cambiado → descarta stage y marca `batch_id = 'handoff_silenced'`, preservando el handoff y cualquier evidencia del ledger externo).
   - Verifica cambios concurrentes de privacidad (`privacy_version` y `forgotten_before` → descarta stage y marca `batch_id = 'privacy_erased'`, sin publicar checkpoint ni memoria obsoleta).
   - Si `memory_turn.forget`: ejecuta `forget_customer` + `erase_customer_checkpoints` (borra canónico y todos los stages del cliente con locks en orden ascendente) sin publicar el stage.
   - En caso normal: `publish_checkpoint_stage(..., consume=True)` (reemplaza canónico y elimina registro + filas del stage en la misma transacción), `store_memory` (aplica `switch`/`clarify`/`save_turn`), `memory_note`, `record_turn_trace`, `escalate_conversation_to_human` (si aplica), `media_files` / transcripciones, `enqueue_outbox_message` y `mark_inbox_processed`.
   - `stage_consumed = True` se marca **únicamente después de confirmar el commit** (o tras verificación durable `_batch_already_committed` ante commit ambiguo). Ante cualquier error o `CancelledError`, se descarta el stage con `discard_checkpoint_stage`.
5. **Despacho posterior (Stage 5)**: `dispatch_outbox_batch(..., commit_each=True)` solo después del commit.
6. **Limpieza automática**: `run_inbox_worker` ejecuta `cleanup_abandoned_stages(settings)` (idempotente, acotada, multitenant, nunca borra stages activos solo por antigüedad; verifica generación reemplazada o lease vencido bajo lock no bloqueante).
7. **Activación y rollback**: `Settings.staged_turn_runtime: bool = True` activa el runtime nuevo por defecto. El camino legado se conserva únicamente si se establece explícitamente `STAGED_TURN_RUNTIME=false` para reversión controlada.

## Orden de locks y prevención de deadlocks
1. Fence de privacidad `pg_advisory_xact_lock(tenant_id, customer_id)`.
2. Lock de turno `pg_advisory_xact_lock(tenant_id, conversation_id)` (ascendente por `conversation_id` en borrado masivo).
3. `conversations` (`FOR UPDATE`).
4. `inbox_messages` (`FOR UPDATE`).
5. `turn_checkpoint_stages` (`FOR UPDATE` en publicación/descarte; `FOR KEY SHARE` en trigger `nova_guard_stage_write`).
6. `checkpoints` / `checkpoint_blobs` / `checkpoint_writes`.

Migración `024_stage_fence_hardening.py` endurece el trigger para cubrir todo prefijo `nova-stage-%` (no solo 32 hex) e indexa `turn_checkpoint_stages(created_at)` para el sweeper.
Migración `025_privacy_fence_and_stage_isolation.py` añade `customers.privacy_version`,
registra la versión en cada stage, valida relaciones compuestas por tenant y bloquea
escrituras staged obsoletas. Los indexadores detached comparan la versión antes de
insertar vectores. No invertir el orden del fence y el lock de conversación.

`test_privacy_fence.py` usa conexiones PostgreSQL independientes y barreras para carreras
de olvido/escritura y embeddings. `test_checkpoint_stage.py` verifica olvido concurrente
con limpieza y publicación de stages. Ambas suites pasaron con PostgreSQL/pgvector
desechable en [CI 50525650870](https://github.com/larzekao9/Agente/actions/runs/50525650870).

## Riesgos residuales
- Sin RLS ni roles DB de mínimo privilegio (aislamiento por aplicación, no frente a compromiso del rol DB).
- `privacy_version` es el fence monotónico; `forgotten_before` se conserva como corte temporal de historial, no como fence único.
- El tracking de medios reduce huérfanos, pero no cubre el fallo entre guardar el objeto y registrar el marcador. La limpieza solo es dry-run; no elimina archivos.
- `orjson 3.13.0` conserva 4 avisos upstream sin versión corregida según `uv audit`.
- El runtime legado (`STAGED_TURN_RUNTIME=false`) mantiene la transacción y locks del turno durante I/O externo; reservarlo para rollback controlado.
- La validación de migraciones y las pruebas concurrentes pasaron en CI desechable 50525650870. El workflow manual de caos no se ejecutó y no está disponible para dispatch hasta existir en la rama predeterminada.
- No se declara listo para producción ni se autoriza caos definitivo hasta completar auditoría independiente.
