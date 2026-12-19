# NOVA V2 — Implementation Handoff (Sprint 2 Pre-Chaos Audit)

Fecha: 2026-12-19.
Repositorio: `https://github.com/larzekao9/Agente`.
Rama autorizada: `feat/nova-v2-provider` (PR draft #1).
Repositorio ARM: `https://github.com/larzekao9/ARM` (`feat/arm-v2-provider`, sin cambios en esta entrega; referencia remota verificada `48b71b1b5910005165e9cc974bbccfe2855ae84e`).

> **Estado al 2026-12-19**: Se implementó localmente la remediación AUD-01 a AUD-08; el informe está en [NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md](./NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md). Ruff, formato, mypy y 917 pruebas unitarias seguras pasaron; la CI desechable [50525650870](https://github.com/larzekao9/Agente/actions/runs/50525650870) pasó en `quality-and-tests` y `arm-http-integration`. **No** se inició caos definitivo, **no** se modificó `main`, **no** se cerraron Issues/PRs y **no** se declara listo para producción.

## 1. Resumen ejecutivo

- **Objetivo**: completar el ciclo de vida seguro de checkpoints provisionales (Bloque A), reestructurar el runtime conversacional en etapas transaccionales cortas sin I/O externo dentro de la transacción principal (Bloque B), reforzar pruebas concurrentes/regresiones (Bloque C), ejecutar auditoría técnica previa a caos (Bloque D), optimizar CI de forma segura y preparar el workflow aislado de caos sin ejecutarlo (Bloque E), y documentar evidencias (Bloque F).
- **Alcance implementado**:
  - Migración `024_stage_fence_hardening.py` (prefijo `nova-stage-%` en `nova_guard_stage_write()` + índice `idx_turn_checkpoint_stages_created_at`).
  - Ciclo de vida completo de checkpoints provisionales en `src/nova/orchestration/checkpoint_stage.py`: `prepare_checkpoint_stage(..., copy_canonical=...)`, `publish_checkpoint_stage(..., consume=True)`, `discard_checkpoint_stage`, `discard_stage_if_abandoned`, `cleanup_abandoned_stages` (idempotente, acotado, multitenant), `erase_customer_checkpoints` (locks en orden ascendente) y `install_stage_write_fence` (advisory lock + skip de DDL si ya está instalado).
  - `src/nova/orchestration/graph.py`: `ensure_checkpoint_schema` instala triggers de protección una vez por proceso; `open_postgres_graph(..., conn=None)` evita `checkpointer.setup()` por turno; `run_agent_turn` acepta `thread_id` opcional.
  - `src/nova/memory/long_term.py`: `forget_customer` integra borrado de checkpoints canónicos y provisionales (`erase_customer_checkpoints`).
  - `src/nova/memory/turn.py`: `prepare_memory` (solo lectura) difiere `forget`/`switch`/`clarify` a `store_memory` en Stage 4 (mantiene `load_memory` compatible).
  - `src/nova/context/vectors.py` y `src/nova/context/rag.py` + `src/nova/orchestration/nodes/specialists.py`: versiones desacopladas (`index_conversation_detached`, `search_conversation_detached`, `answer_detached`) sin transacciones abiertas durante `embed()` ni `chat()`.
  - `src/nova/orchestration/turn_service.py` y `src/nova/config.py`: runtime por etapas activo por defecto (`staged_turn_runtime: bool = True`), fences de `handoff` y privacidad (`forgotten_before`), manejo de `CancelledError` con descarte seguro del stage, recuperación de commit ambiguo (`_batch_already_committed`), y sweeper de stages abandonados en `run_inbox_worker`.
  - Bug real detectado y corregido durante pruebas PostgreSQL locales: `stage_consumed = True` se marcaba antes de confirmar `conn.commit()`, lo que impedía descartar el stage tras un rollback en Stage 4. Corregido para marcarse únicamente tras commit confirmado o recuperación durable verificada.
  - CI optimizada de forma segura (`.github/workflows/ci.yml`): `workflow_dispatch`, `concurrency` con cancelación de corridas obsoletas, inclusión de `tests/test_staged_turn_runtime.py` en integración PG ordinaria.
  - Workflow manual de caos preparado (`.github/workflows/chaos.yml`): aislado sobre PostgreSQL desechable `nova_eval_agent_000000000001`, sin credenciales reales; **no ejecutado**.
  - Compatibilidad de `tests/test_inbox_chaos.py::test_checkpoint_rolls_back_with_failed_turn` actualizada para escribir al `thread_id` provisional del turno y verificar `0` filas tanto en `checkpoints` canónico como en `turn_checkpoint_stages`.
- **Trabajo pendiente (fuera de alcance / tras auditoría)**:
  - Verificación de CI completa en GitHub Actions tras push de esta entrega (incluida integración PG16/pgvector real y job `arm-http-integration`).
  - Campaña definitiva de caos (solo tras aprobación explícita de ChatGPT).
  - RLS y roles PostgreSQL de mínimo privilegio, GC físico de archivos multimedia (solo existe tracking/dry-run), flujo auditado de cierre manual de operaciones externas, SLA de retención y remediación de `orjson 3.13.0` cuando exista versión corregida upstream.

## 2. Referencias Git

- **Agente** (`D:\Agente`, rama `feat/nova-v2-provider`):
  - SHA inicial: `e989b2f0cb0134f9434460d4288e8d84872a9dd8` (CI previa `50518848811`, success).
  - SHA final: *ver informe final tras push agrupado (este documento se incluye en el commit de documentación).*
- **ARM** (`D:\ARM`, sin modificaciones):
  - SHA local: `fe4958f` (`feat/arm-v2-provider`, 8 commits detrás de remoto).
  - SHA remoto verificado: `48b71b1b5910005165e9cc974bbccfe2855ae84e`.
- **Archivos principales creados/modificados**:
  - `migrations/versions/024_stage_fence_hardening.py` (nuevo)
  - `src/nova/orchestration/checkpoint_stage.py`
  - `src/nova/orchestration/graph.py`
  - `src/nova/orchestration/turn_service.py`
  - `src/nova/orchestration/nodes/specialists.py`
  - `src/nova/memory/long_term.py`
  - `src/nova/memory/turn.py`
  - `src/nova/context/vectors.py`
  - `src/nova/context/rag.py`
  - `src/nova/config.py`
  - `tests/test_checkpoint_stage.py`
  - `tests/test_staged_turn_runtime.py` (nuevo)
  - `tests/test_staged_runtime_unit.py` (nuevo)
  - `tests/test_inbox_chaos.py`
  - `.github/workflows/ci.yml`
  - `.github/workflows/chaos.yml` (nuevo)
  - `docs/adr/ADR-004-staged-turn-publication.md`
  - `docs/NOVA-V2-OPERATIONS-RUNBOOK.md`
  - `docs/NOVA-V2-CONTINUATION-PLAN.md`
  - `docs/NOVA-V2-IMPLEMENTATION-HANDOFF.md` (nuevo)

## 3. Arquitectura

### Flujo anterior
`_claim_inbox` (commit corto) → `conn` abierta durante `process_conversation_inbox`, descarga de medios, transcripción, embeddings (`_related_past`), `load_memory` (con mutaciones), `AsyncPostgresSaver(conn)`, llamadas ARM/LLM, `record_turn_trace`, `escalate_conversation_to_human`, `enqueue_outbox_message` y `mark_inbox_processed` → `commit`.

### Flujo nuevo (`STAGED_TURN_RUNTIME=true`, por defecto)
1. **Stage 1 — Claim durable**: transacción corta (`turn_lock` → `inbox_messages` a `processing` + `turn_generation + 1` + `lease_expires_at` → `commit`).
2. **Stage 2a — Preparación corta**: verifica `owns_live_claim`, evalúa `maybe_release_stale_handoff` / `is_conversation_in_handoff` / `check_message_limit`, captura `forgotten_before`, `handoff_resumed_at`, memorias, resúmenes y `last_reply` → `commit` y cierre.
3. **Stage 3a — Medios externos**: descarga de adjuntos y transcripción de audio sin transacción abierta.
4. **Stage 2b — Preparación de stage**: `ensure_checkpoint_schema` fuera de tx del turno; tx corta verifica `owns_live_claim`, `status`, `forgotten_before`, `handoff_resumed_at`, lee `transcript`, llama `prepare_memory` (solo lectura) y registra el stage en `turn_checkpoint_stages` (`copy_canonical=not memory_turn.forget`) → `commit` y cierre.
5. **Stage 3b — Procesamiento externo**: `index_conversation_detached` / `search_conversation_detached`, `rag_service.answer_detached`, ARM (ledger corto independiente), LLM y LangGraph sobre `nova-stage-<hex>` (autocommit protegido por `nova_stage_write_guard`). Cero transacciones de turno abiertas.
6. **Stage 4 — Publicación atómica**: tx corta acotada (`turn_lock` → `owns_live_claim` → revalidación de `handoff` y `forgotten_before` → `forget_customer`+`erase_customer_checkpoints` o `publish_checkpoint_stage(..., consume=True)` → `store_memory` → `save_memory` → `media_files`/transcripciones → `record_turn_trace` → `escalate_conversation_to_human` → `enqueue_outbox_message` → `mark_inbox_processed` → `commit`). Commit ambiguo consulta `_batch_already_committed` antes de fallar.
7. **Stage 5 — Despacho outbox**: `dispatch_outbox_batch(..., commit_each=True)` tras commit.

### Orden de adquisición de locks
`pg_advisory_xact_lock(tenant, conv)` → `conversations FOR UPDATE` → `inbox_messages FOR UPDATE` → `turn_checkpoint_stages` (`FOR UPDATE` en publicación/descarte, `FOR KEY SHARE` en trigger) → `checkpoints` / `checkpoint_blobs` / `checkpoint_writes`.

## 4. Evidencias de pruebas

| Ejecución | Entorno | Comando | Resultado | Aprobadas | Fallidas | Omitidas / motivo | Duración |
|---|---|---|---|---:|---:|---|---:|
| Línea base lint/tipos | Windows, Python 3.13.18, `uv` | `ruff check`, `ruff format --check`, `mypy src` | OK | — | 0 | — | < 5s |
| Línea base unitaria | Windows, sin PG 5433 | `pytest -m "not integration" -q` | Parcial (entorno) | 929 | 10 | 36 skipped (9 PG 5433 apagado, 1 `0o600` NTFS) | 27.55s |
| Post-A/B/C lint/tipos | Windows, Python 3.13.18 | `ruff check`, `ruff format --check`, `mypy src` | OK | — | 0 | — (219 archivos formateados, 129 mypy) | < 5s |
| Unitaria focalizada + standalone | Windows, sin DB | `pytest test_staged_runtime_unit test_operation_* test_standalone` | OK | 39 | 0 | 0 | 0.98s |
| Integración staging + runtime + ops | Clúster PG18 desechable local (`127.0.0.1:55432`, sin `pgvector`*) | `pytest -m integration -v test_checkpoint_stage test_staged_turn_runtime test_operation_postgres_integration` | OK | 20 | 0 | 0 | 8.99s |
| Regresión amplia local | Clúster PG18 desechable local (`127.0.0.1:55432`*) | `pytest -q test_delivery_db test_long_term test_memory test_topics test_rate_limit test_operation_repository test_phase2/5/7/8 test_arm_events scripts/test_benchmark_*` | OK (salvo guard CI) | 158 + 18 subtests | 1 | `test_guardrail_recovery_with_postgres_checkpoint` exige `GITHUB_ACTIONS=true` | 4.47s |
| Auditoría de dependencias | Windows, `uv.lock` | `uv audit --locked --no-dev` | Hallazgo residual | — | 4 CVE `orjson` | `cryptography 51.0.1`: 0 CVE; `orjson 3.13.0`: sin fix upstream | < 2s |

*\*Nota honesta de entorno*: En el host local Windows no está disponible `pgvector` ni el PG16 de 5433. Las pruebas locales de PostgreSQL se ejecutaron sobre un clúster PG18 100% desechable en carpeta scratch (`127.0.0.1:55432`, detenido tras las pruebas) aplicando los DDL de las migraciones 001–024 con sustitución de `vector(1024)` por `TEXT`. La verificación real de `alembic upgrade head`, `pgvector` y `arm-http-integration` se ejecuta en GitHub Actions (`pgvector/pgvector:pg16`). No se tocó ninguna base habitual ni el puerto 5432/5433.

## 5. Matriz de aceptación

| ID | Requisito | Estado | Archivo(s) principal(es) | Prueba asociada | Evidencia | Riesgo residual |
|---|---|---|---|---|---|---|
| A.1–A.2 | Compatibilidad staging con LangGraph (`checkpoints`, `blobs`, `writes`, `parent_id`, `ns`, subgrafos, historial, sin fugas `nova-stage-`) | Implementado y validado | `checkpoint_stage.py`, `graph.py` | `test_stage_roundtrip_subgraphs_blobs_writes_and_history` | PASS (PG18 desechable; pendiente CI PG16) | — |
| A.3 | Seguridad concurrente (lease vencido, generación nueva, escritura tras borrado, escritor vs descarte, recuperación paralela, tenant cruzado, rollback, no deadlock) | Implementado y validado | `checkpoint_stage.py`, `024_stage_fence_hardening.py` | `test_checkpoint_stage.py` (7 pruebas) | PASS 7/7 (PG18 desechable) | — |
| A.4 | Limpieza automática idempotente, acotada, multitenant, no borra activos por antigüedad | Implementado y validado | `checkpoint_stage.py`, `turn_service.py` | `test_concurrent_cleanup_abandoned_preserves_active_and_isolates_tenant` | PASS | — |
| A.5 | Privacidad e integración con `forget_customer` y no resurrección | Implementado y validado | `checkpoint_stage.py`, `memory/long_term.py`, `turn_service.py` | `test_erase_customer_checkpoints_and_concurrent_fence_install`, `test_concurrent_privacy_erase_blocks_stale_publication` | PASS | P3: `forgotten_before` usa `TIMESTAMPTZ` |
| A.6 | Triggers instalados antes de escrituras provisionales, sin DDL por turno, idempotente concurrente | Implementado y validado | `graph.py`, `checkpoint_stage.py`, `024_stage_fence_hardening.py` | `test_write_fence_rejects_non_hex_stage_and_wrong_tenant_discard`, `test_erase_customer_checkpoints_and_concurrent_fence_install` | PASS | Downgrade 024 validado por diseño (pendiente test Alembic en CI) |
| B.1–B.2 | Claim durable y preparación sin mutaciones prematuras | Implementado y validado | `turn_service.py`, `memory/turn.py` | `test_prepare_memory_defers_forget_until_store_memory`, `test_new_message_during_turn_stays_pending_for_next_turn` | PASS | — |
| B.3 | Procesamiento externo sin transacción abierta (`pg_stat_activity`), RAG y vectores desacoplados | Implementado y validado | `turn_service.py`, `context/vectors.py`, `context/rag.py`, `specialists.py` | `test_no_open_transaction_during_external_wait`, `test_rag_answer_detached_calls_gateway_outside_db_connection`, `test_vectors_detached_embed_outside_db_connection` | PASS (`idle in transaction == 0`) | — |
| B.4–B.5 | Publicación atómica (checkpoint, memoria, traza, inbox, outbox), rollback limpio y despacho posterior | Implementado y validado | `turn_service.py` | `test_publish_failure_rolls_back_atomically_and_discards_stage`, `test_ambiguous_commit_recovers_from_durable_evidence` | PASS (corregido bug de `stage_consumed` pre-commit) | — |
| B.6 | Preservación de ledger externo, autorización, fencing y claves históricas ARM | Implementado y validado | `operations/*`, `arm/*` | `test_operation_postgres_integration.py` (5/5) + suite unitaria ops | PASS | Job `arm-http-integration` pendiente en CI tras push |
| B.7 | Handoff concurrente silencia respuesta obsoleta y conserva handoff | Implementado y validado | `turn_service.py` | `test_concurrent_handoff_silences_stale_reply_and_preserves_handoff` | PASS | — |
| B.8 | Compatibilidad y activación por defecto (`STAGED_TURN_RUNTIME=true`) | Implementado y validado | `config.py`, `turn_service.py` | `test_staged_turn_runtime_enabled_by_default`, `test_standalone.py` | PASS | — |
| C.1–C.3 | Concurrencia, dos workers, tenants paralelos, cancelación, independencia de ARM | Implementado y validado | `tests/test_checkpoint_stage.py`, `tests/test_staged_turn_runtime.py`, `tests/test_standalone.py` | Suites anteriores | PASS | Validación `pgvector`/PG16 + ARM real pendiente en CI |
| D | Auditoría técnica previa a caos | Implementado y validado | Este documento | Inspección de diff, locks, logs, `uv audit` | Hallazgos clasificados abajo | Riesgos P1/P2 externos documentados |
| E.2 | Optimización segura de CI sin quitar checks obligatorios | Implementado y validado | `.github/workflows/ci.yml` | Revisión de workflow + push | `concurrency` + `workflow_dispatch` + `test_staged_turn_runtime.py` | Branch protection 404 (no verificable) |
| E.3 | Workflow manual aislado de caos (sin ejecutar) | Implementado, pendiente de validación | `.github/workflows/chaos.yml`, `tests/test_inbox_chaos.py` | No ejecutado por restricción | Listo para ejecución tras aprobación de ChatGPT | Requiere autorización |
| F | Documentación y handoff | Implementado y validado | `ADR-004`, `RUNBOOK`, `CONTINUATION-PLAN`, `HANDOFF` | Revisión de consistencia | Completo | — |

## 6. Hallazgos y riesgos

| Severidad | Hallazgo | Estado | Mitigación / impacto |
|---|---|---|---|
| **P0 (corregido)** | `stage_consumed = True` se asignaba antes de `conn.commit()` en Stage 4; ante fallo previo al commit el rollback restauraba el stage pero omitía su descarte inmediato. | **Corregido** | Se asigna solo tras `commit()` confirmado (o `_batch_already_committed` positivo). Validado por `test_publish_failure_rolls_back_atomically_and_discards_stage`. |
| **P1 (corregido)** | `ensure_checkpoint_schema` no instalaba los triggers `nova_stage_write_guard`, y `open_postgres_graph(conn=None)` ejecutaba `checkpointer.setup()` en cada turno. | **Corregido** | `install_stage_write_fence` se ejecuta una vez por proceso bajo advisory lock; falla cerrado si falta migración 023. |
| **P1 (corregido)** | `tests/test_inbox_chaos.py::test_checkpoint_rolls_back_with_failed_turn` escribía al `thread_id` canónico en vez de `kwargs["thread_id"]` (stage). | **Corregido** | Actualizado para usar `kwargs.get("thread_id") or thread` y verificar también `turn_checkpoint_stages == 0`. |
| **P1 (residual, externo)** | `orjson 3.13.0` presenta 4 CVE upstream sin versión corregida disponible según `uv audit` (`CVE-2026-111189`, `CVE-2026-120506`, `CVE-2026-111186`, `CVE-2026-111182`). | Abierto (upstream) | Dependencia transitiva; no se habilitan datos reales ni producción. Monitorear actualización de `orjson`. |
| **P2 (residual)** | Ausencia de RLS en PostgreSQL (aislamiento aplicado a nivel de aplicación). | Abierto | Restringir credenciales del rol DB y respaldos; documentado en Runbook. |
| **P2 (residual)** | Medios descargados en Stage 3a antes de un fallo de Stage 4 pueden quedar huérfanos en disco/storage sin fila en `media_files`. | Abierto | Requiere GC separado de almacenamiento en siguiente sprint. |
| **P2 (residual)** | Posible deadlock AB-BA teórico si un mismo cliente confirma borrado simultáneamente en dos conversaciones distintas (`erase_customer_checkpoints` cuando `locked_conversation_id` ya está tomado). | Abierto | Baja probabilidad; PostgreSQL aborta una transacción y el worker la reintenta sin pérdida de consistencia. |
| **P2 (residual)** | Sin SLA de retención aprobado ni flujo auditado de cierre manual de operaciones externas con doble control. | Abierto | Documentado en `NOVA-V2-OPERATIONS-RUNBOOK.md`. |
| **P3 (residual)** | `forgotten_before` usa `TIMESTAMPTZ` (microsegundos) como fence de privacidad en lugar de un contador monotónico `privacy_version`. | Abierto | Candidato de endurecimiento para S3. |
| **P3 (residual)** | `test_local_private_storage_validation_and_permissions` falla en Windows NTFS por `mode == 0o600` (POSIX). | Entorno local | Pasa en Linux CI; no se modifica ni desactiva la prueba. |

## 7. Issues y PRs relacionados

- **PR draft**: `larzekao9/Agente#1` (`feat/nova-v2-provider` → `main`). No fusionado.
- **Épica**: `larzekao9/Agente#3` (Sprint 2 integridad/seguridad transaccional). No cerrar.
- **Issues asociados**:
  - `larzekao9/Agente#9` (worker durable de inbox, leases, recuperación, atomicidad checkpoint/inbox/outbox): **candidato a revisión para cierre tras auditoría, CI verde y campaña de caos autorizada**.
  - `larzekao9/Agente#10` (timestamps y transiciones atómicas de handoff): preservado y reforzado frente a handoff concurrente en Stage 4.
  - `larzekao9/Agente#11`, `#5`, `#4`: sin cambios directos en esta entrega; permanecen abiertos.
  - `larzekao9/ARM#2`, `#5`, `#6`: ARM sin modificaciones en esta entrega.

No se ha cerrado ningún Issue, PR ni Sprint.

## 8. Addendum de remediación AUD (2026-12-19)

Las referencias históricas a `forgotten_before` como fence único y a la ausencia de
tracking de medios corresponden al estado previo de este handoff. Ahora se añade
`privacy_version` monotónico, se valida la versión al publicar los stages y los objetos
provisionales tienen marcadores con leases; su eliminación física continúa deshabilitada.
El estado y la evidencia por AUD, hallazgos de dependencias, limitaciones locales y
validación pendiente en CI están detallados en
[NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md](./NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md).
