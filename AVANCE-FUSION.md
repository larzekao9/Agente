# Avance de Fusión Cerquita → Agente ARM (`feat/fusion-cerquita`)

Worktree: `/Users/larzekao/Desktop/Trabajo/agente-fusion`
Rama: `feat/fusion-cerquita` (creada desde `c451507` de `agente-nuevo-cerebro`)
Fuente Cerquita: `/Users/larzekao/Proyectos/ventas-whatsapp/agente-ventas` (`a68187b..36e5015`)
Base de datos de pruebas: `fusion_test`

## Completado

### Preparación (Sección 2)
- Worktree `agente-fusion` creado en rama `feat/fusion-cerquita` sobre `c451507`.
- Entorno virtual sincronizado con `uv sync --frozen` (Python 3.13.13, 74 paquetes).
- Base de datos `fusion_test` creada y migrada a `016_human_inbox`.

### Fase 1 — Base de resiliencia (Grupo A + `config.py` + `conftest.py` + `.env.example`)
- Parche de Grupo A aplicado limpio (`git apply`, 0 conflictos) sobre 17 archivos:
  - `src/nova/infra/db.py`
  - `src/nova/infra/models_gateway.py`
  - `src/nova/ops/salud_ia.py` (nuevo)
  - `src/nova/orchestration/fila.py` (nuevo)
  - `src/nova/orchestration/graph.py`
  - `src/nova/context/vectors.py`
  - `src/nova/context/transcript.py`
  - `src/nova/execution/choices.py`
  - `src/nova/execution/receipt_extractor.py`
  - `src/nova/security/fugas.py` (nuevo)
  - `src/nova/security/molestia.py`
  - `src/nova/security/handoff.py`
  - `src/nova/channel/delivery.py`
  - `src/nova/channel/escribiendo.py` (nuevo)
  - `src/nova/channel/outbox_worker.py`
  - `src/nova/arm/cache.py`
  - `src/nova/config.py`
- Pruebas del Grupo A copiadas desde `36e5015`:
  - `tests/test_delivery.py`
  - `tests/test_molestia.py`
  - `tests/test_handoff_resilience.py`
  - `tests/test_fila.py` (nuevo)
  - `tests/test_escribiendo.py` (nuevo)
- Ajustes de Fase 1.2 aplicados:
  - `src/nova/config.py`: `memoria_vectorial = True`, `seguimiento_horas = 0.0`, `anthropic_max_concurrent = 3`, eliminado `saludo_navidad`, añadido `hechos_modo = "observar"`, actualizado comentario de `agent_mode`.
  - `tests/conftest.py`: `os.environ.setdefault("AGENT_MODE", "actual")` y `os.environ.setdefault("MODEL_PROVIDER", "ollama")`.
  - `.env.example`: documentadas las variables nuevas de la Sección 6 del plan.

#### Salida real de verificaciones (Fase 1)
- `uv run alembic upgrade head`: migraciones `001_initial_foundation` → `016_human_inbox` aplicadas sin errores en `fusion_test`.
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `193 files already formatted`
- `uv run mypy src`: `Found 18 errors in 4 files (checked 115 source files)` (línea base de `c451507`: 18 errores preexistentes en `vistas.py`, `arm_inbox_router.py`, `herramientas.py` y `turn_service.py`; 0 errores nuevos).
- `uv run pytest -m "not integration" -q`: `992 passed, 24 deselected in 5.82s`
- `uv run pytest tests/test_delivery.py tests/test_molestia.py tests/test_handoff_resilience.py tests/test_fila.py tests/test_escribiendo.py -q`: `41 passed in 0.92s`

### Fase 2 — Entrada, cola y salida
- `src/nova/channel/repository.py`: filtros `mensaje_para_enviar` y `texto_para_enviar` en `enqueue_outbox_message`, `known_inbound_ids` y `discard_wait_notices`.
- `src/nova/channel/entrada.py` (nuevo): deduplicación de entrantes devolviendo `(ids_guardados, conversaciones)`.
- `src/nova/channel/webhook_router.py`: usa `guardar_entrantes`.
- `src/nova/channel/recuperar.py` (nuevo): recuperación de entrantes del historial de Kapso (apagada mientras `RECUPERAR_ENTRANTES_DESDE` esté vacío).
- `src/nova/channel/dispatcher.py`: filtro de fugas en salida y corte del lote tras 2 conversaciones en espera por fallo de Kapso.
- `src/nova/channel/kapso_adapter.py`: guarda `if self._es_simulador(): return` en `marcar_leido_y_escribiendo`.
- `src/nova/sim/router.py`: endpoint `fake_kapso_historial`.
- `tests/test_fase2_entrada_salida.py` (nuevo): 4 pruebas de deduplicación, fugas, corte 503 y preservación de IDs de botones delivery.

#### Salida real de verificaciones (Fase 2)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `196 files already formatted`
- `uv run mypy src`: `Found 18 errors in 4 files (checked 117 source files)`
- `uv run pytest -m "not integration" -q`: `996 passed, 24 deselected in 3.98s`
- `uv run pytest tests/test_arm_events.py tests/test_eventos_delivery.py tests/test_kapso_imagenes.py tests/test_bandeja_arm.py tests/test_fase2_entrada_salida.py -q`: `50 passed in 0.74s`

## Pendiente

- Fase 3 — El turno y `main.py`
- Fase 4 — Herramientas del agente
- Fase 5 — Hechos comprobados y cerebro
- Fase 6 — Ayuda para pagar y reclamos
- Fase 7 — Recordatorios y bandeja ARM
- Fase 8 — Ensayo completo (simulacros y verificación final)
- Fase 9 — Panel del ARM (opcional, aparte)
