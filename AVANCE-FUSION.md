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

### Fase 3 — El turno y `main.py`
- `src/nova/orchestration/turn_service.py`: `_abrir_grafo()` perezoso + `preparar_memoria_del_grafo`, `AVISO_ESPERA` (sin 🎄), `_esperar_si_se_puede`, `_avisar_espera`, `_pasar_por_falla`, `except EnEspera` con rollback y `discard_wait_notices`, `escribiendo(...)`, guarda `memoria_vectorial` en `_related_past`, `la_fila(...)` en `process_webhook_turn`, `rescatar_pendientes` + `MAX_RESCATES`, `anotar_turno(..., avance=...)` + `hay_que_avisar`, `ClaudeVisionReceiptExtractor` en el camino con herramientas, exclusión de aviso de espera en `_last_reply_text`, y regla 3.5 (QR `image_base64` nunca va con botones). Conserva `recover_pending_inbox_conversations` y el paso al grafo en modos de emergencia.
- `src/nova/agente/herramientas.py` y `src/nova/agente/cerebro.py`: regla 3.4 (`t.escrituras`, `ErrorTrasEscritura`, `_conversar_o_cerrar`) para no repetir escrituras en el ARM tras una falla de Claude o del ARM.
- `src/nova/main.py`: `abrir_pool`/`cerrar_pool`, `_rescatar`, `run_recuperar`, campo `ia` en `/health` y bloqueo de producción si no usa `AGENT_MODE=herramientas` + `MODEL_PROVIDER=anthropic`.
- `tests/apoyo_fusion.py` y `tests/test_fase3_turno.py` (nuevos): 12 pruebas cubriendo todos los casos obligatorios de Fase 3.
- Pruebas heredadas ajustadas (explicado):
  - `tests/test_production_guards.py` y `tests/test_sim_phase1.py`: pasan `agent_mode="herramientas"`, `model_provider="anthropic"` y `anthropic_api_key` al construir `Settings(nova_env="production")` debido al nuevo bloqueo de producción en `main.py`.
  - `tests/test_fotos_nuevo_cerebro.py` (`test_14_excepcion_nuevo_cerebro_con_foto_cae_al_anterior`): ajustada a la regla 3.3 (si herramientas falla, pasa a persona en lugar de caer al grafo antiguo).

#### Salida real de verificaciones (Fase 3)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `211 files already formatted`
- `uv run mypy src`: `Found 12 errors in 3 files (checked 130 source files)`
- `uv run pytest -m "not integration" -q`: `1008 passed, 24 deselected in 4.13s`

### Fase 4 — Herramientas del agente
- `src/nova/agente/herramientas.py`: `a_medida`, `_segun`, `_ESQUEMAS`, `_con_ids_del_catalogo` (conservando mayúsculas/minúsculas reales del catálogo en `_items`, `_cantidades`, `pedidos_abiertos`, `quitar`, `mostrar_productos` y `ver_ofertas`, manteniendo `.upper()` solo en códigos de pedido), `codigos_en_revision`, `es_vulgar` en `_nombre_dicho`, lectura de foto con `SEGUNDOS_LECTURA_FOTO = 25.0` y `t.lectura`, detección de QR devuelto (monto 0 sin operación), campos nuevos de `Turno` (`en_revision`, `productos`, `lectura`, `pedidos`, `pedidos_leidos`, `hechas`, `ficha`, `persona_avisada`, `ya_pagados`), actualización de `t.pedidos_abiertos` tras `modificar_pedido` y comparación case-insensitive de productos repetidos. Se mantienen las 23 herramientas.
- `tests/test_fase4_herramientas.py` (nuevo): 7 pruebas cubriendo todos los casos obligatorios de Fase 4.

#### Salida real de verificaciones (Fase 4)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `199 files already formatted`
- `uv run mypy src`: `Found 10 errors in 2 files (checked 117 source files)`
- `uv run pytest -m "not integration" -q`: `1015 passed, 24 deselected in 4.07s`

### Fase 5 — Hechos comprobados y cerebro
- `src/nova/agente/intenciones.py` (nuevo): funciones puras de detección de intenciones, trato y anti-repetición (`es_calco`, `sin_lo_ya_dicho`, etc.) adaptadas a tienda física.
- `src/nova/agente/hechos.py` (nuevo): verificación de hechos adaptada a tienda física + ARM (`Entrega`, `reembolsados`, `pagoEstado=None`, distinción pago del pedido vs pago del envío, exclusión de unidades de medida en `_MONTO`, recojo sin costo, ofertas vigentes, `metodosPago`, códigos largos en ficha del producto, `verdad()` en usted y tú).
- `src/nova/agente/cerebro.py`: `_estado`, `_sin_respaldo`, `ESTADO COMPROBADO POR EL SISTEMA` siempre en `_sistema`, `_del_cliente` preservando `[Ubicación]`, control de respuesta cortada (`max_tokens`) y fugas en `_conversar`, `_revisar` con pedidos propios / negación en `confirma_pago` / `cambio_sin_hacer` / `pago_no_recibido`, `_revisar_todo` con `suplanta_persona` y `es_calco`, limpieza de repeticiones sin respaldo innecesario, `VERSION = "herramientas:arm-v2"`, y modos `hechos_modo` (`observar` / `corregir` / `apagado`).
- `tests/test_fase5_hechos.py` (nuevo): 129 pruebas (63 mentiras, 62 verdades, reembolsados/None, `verdad`/`corregir` y modos `observar`/`corregir`/`apagado`).

#### Salida real de verificaciones (Fase 5)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `202 files already formatted`
- `uv run mypy src`: `Found 10 errors in 2 files (checked 119 source files)`
- `uv run pytest -m "not integration" -q`: `1144 passed, 24 deselected in 4.41s`

### Fase 6 — Ayuda para pagar y reclamos
- `src/nova/agente/cobro.py` (nuevo): respuestas por código (`atender_reclamo`, `pedir_el_comprobante`, `ayudar_a_pagar`, `cobrar`, `espera_comprobante`, `intentar_cobro`) con guardas de 1 pedido abierto, sin carrito/confirmación pendiente, sin envío por pagar (`delivery.estado == "por_pagar"`), sin pedido de persona, y respeto a `info.qr is None` mostrando `metodosPago`.
- `src/nova/agente/cerebro.py`: integrado `cobro.intentar_cobro` en el punto exacto de la sección 6.3 (después de botones `envio:*`, ubicación y clasificación de foto, y antes de pide persona / comprobante solo / Claude), y soporte para `tipo_foto == "qr"`.
- `tests/test_fase6_cobro.py` (nuevo): 6 pruebas cubriendo todos los casos obligatorios de Fase 6.

#### Salida real de verificaciones (Fase 6)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `204 files already formatted`
- `uv run mypy src`: `Found 10 errors in 2 files (checked 120 source files)`
- `uv run pytest -m "not integration" -q`: `1150 passed, 24 deselected in 4.10s`

### Fase 7 — Recordatorios y bandeja ARM
- `src/nova/channel/seguimiento.py` (nuevo): seguimiento proactivo apagado por defecto (`SEGUIMIENTO_HORAS=0`), adaptado a tienda física (`pending_cart` de `load_topic`, re-verificación de stock y precio antes de `a_medias`, `Producto.foto`, `settings.agent_trato`, sin `saludo:%`, horario 8:00–21:00 Bolivia, tope 23 h, bloqueo por conversación, verificación en Kapso y silenciamiento manual).
- `src/nova/main.py`: conectado `run_seguimiento` (no arranca con `SEGUIMIENTO_HORAS=0`).
- `src/nova/channel/arm_inbox_router.py`: `_leer`, orden por `orden`, `mediaUrl`, `_imagen_enviada` (`salida/<id>`), `nota_del_lead`, `nivel`, `seguimiento`, `resumen`, `recordatorio`, y `POST /arm/bandeja/conversaciones/{conv_id}/recordatorio` (sin campos de Navidad/saludo).
- `src/nova/channel/arm_events_router.py`: `omitir_simulados`, `reiniciar` al aprobar pago y `marcar_broma` en rechazo por broma (textos, plantillas y botones sin cambios).
- `tests/test_fase7_seguimiento_bandeja.py` (nuevo): 4 pruebas cubriendo todos los casos obligatorios de Fase 7.

#### Salida real de verificaciones (Fase 7)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `206 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 121 source files)`
- `uv run pytest -m "not integration" -q`: `1154 passed, 24 deselected in 4.62s`

### Fase 8 — Ensayo completo (Simulacros y verificación final)
- `scripts/aguante/` (nuevo, adaptado a tienda física + ARM falso, sin dependencia de `tarjetas-navidenas`):
  - `scripts/aguante/falsos.py`: Claude, Kapso y ARM físico falso (`/api/arm/v1/*`).
  - `scripts/aguante/caidas.py`: simulacros `ia`, `ia_principal`, `saldo`, `kapso`, `arm` (nuevo) y `agente`.
  - `scripts/aguante/aguante.py`: carga concurrente (`carga 30 100`) y ejecución de caídas contra `uvicorn nova.main:app` en `NOVA_ENV=production`.
- `src/nova/orchestration/fila.py`: limpiado comentario con la palabra «PIN» para dejar la búsqueda final de Sección 7 en 0 coincidencias.

#### Salida real de simulacros (Fase 8.1)
- `carga=30`: `OK · contestados 30/30 · repetidos 0 · cruces 0 · conns_pg=12 · ia_max=3 · total 49.4s`
- `carga=100`: `OK · contestados 100/100 · repetidos 0 · cruces 0 · conns_pg=12 · ia_max=3 · total 4.0s`
- `ia` (503): `OK · contestados 10/10 · cruces 0 · total 5.8s`
- `ia_principal`: `OK · contestados 10/10 · cruces 0 · total 5.8s`
- `saldo` (401): `OK · contestados 10/10 · cruces 0 · total 5.8s`
- `kapso` (503): `OK · contestados 10/10 · cruces 0 · total 33.0s`
- `arm` (503): `OK · contestados 10/10 · cruces 0 · total 5.8s`
- `agente` (reinicio brusco): `OK · contestados 10/10 · cruces 0 · total 48.8s`

#### Verificación final (Secciones 7 y 8)
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `206 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 121 source files)` (línea base era 18)
- `uv run pytest -m "not integration" -q`: `1154 passed, 24 deselected in 4.55s`
- `git diff c451507 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts migrations`: vacío (0 cambios)
- Búsqueda final (Sección 7): 0 coincidencias
- Herramientas en `TOOLS`: 23

### Correcciones de auditoría (`CORRECCIONES.md`, puntos 1 a 9; punto 10 ya en `8f8bfcb`)
- **Commit puntos 1–7 y 9 (`b8cce4c`)**:
  - Punto 1 (`intenciones.py`, `cobro.py`): `se_siente_estafado` exige acusación dirigida a la tienda, excluye palabras del catálogo (`t.nombres_catalogo`), preguntas por productos y falsos positivos (`robo`, `enganche`, `robot`, `ladrones` de cámaras).
  - Punto 2 (`cobro.py`): `atender_reclamo` y `ayudar_a_pagar` comprueban `t.pasar_a_persona` tras llamar a `pasar_a_persona`; si falló el ARM, devuelven `""`.
  - Punto 3 (`cerebro.py`, `cobro.py`): `PERSON_RE` se evalúa antes de `cobro.intentar_cobro`.
  - Punto 4 (`cobro.py`): `intentar_cobro` ejecuta cada guion en secuencia (nunca todos a la vez).
  - Punto 5 (`graph.py`, `main.py`): `preparar_memoria_del_grafo` protegida con `asyncio.Lock` por bucle y llamada en `lifespan` tras `abrir_pool`.
  - Punto 6 (`hechos.py`, `test_fase5_hechos.py`): ampliados estados falsos de entrega/recojo («ya salió», «está yendo», «puede pasar a recogerlo», «despachamos»), corregido `_CUANDO_PASO` con subjuntivo «esté», y `publicado` restringido a ofertas del producto consultado o salida de `ver_ofertas`.
  - Punto 7 (`herramientas.py`, `cerebro.py`): `t.vistas_de_escritura` separa vistas nacidas de una escritura real de vistas previas (`mostrar_productos`).
  - Punto 9 (`cerebro.py`): lectura de foto en paralelo (`t.lectura`), `t.persona_avisada` cargada desde la charla, y en `_conversar` tras fuga no se reenvía el texto con etiqueta a Claude (y si falla dos veces devuelve `""`).
  - Copiado `tests/test_auditoria_fusion.py` sin modificar sus 34 casos.
- **Commit punto 8**:
  - `scripts/aguante/` actualizado con PostgreSQL temporal propio (`initdb` + `pg_ctl` en puerto 54341), verificación de puertos libres sin matar procesos ajenos, endpoints reales camelCase `/api/arm/v1/<operacion>`, recorrido de compra completo (2 turnos `armar_pedido` → `confirmar_pedido`) verificando 0 pedidos duplicados, 0 `pending`, respuesta real no-`espera` en BD, ≤ 1 aviso por espera, caídas de IA de 35 s, `ia_colgada`, reinicio brusco de PostgreSQL temporal y límite `peor_espera <= 15s` en `carga`.

#### Salida real de verificaciones tras correcciones
- `uv run pytest tests/test_auditoria_fusion.py -q`: `34 passed in 1.04s`
- `uv run pytest -m "not integration" -q`: `1197 passed, 24 deselected in 4.38s`
- `uv run ruff check src tests`: `All checks passed!`
- `uv run ruff format --check src tests`: `207 files already formatted`
- `uv run mypy src`: `Found 2 errors in 2 files (checked 121 source files)`
- `git diff c451507 -- src/nova/arm/client.py src/nova/arm/schemas.py contracts migrations`: vacío
- `carga 30 100` sobre base nueva:
  - `OK    carga=30  · contestados 30/30 · pending 0 · peor_espera 1.39s · repetidos 0 · cruces 0 · conns_pg=14 · ckpt_err=0 · rescates=0 · total 1.5s`
  - `OK    carga=100 · contestados 100/100 · pending 0 · peor_espera 3.60s · repetidos 0 · cruces 0 · conns_pg=14 · ckpt_err=0 · rescates=0 · total 4.5s`
- Los 8 simulacros (`caidas`):
  - `OK    ia            La IA contesta 503 durante 35 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 1 · pedidos 6 (dup 0) · cruces 0 · total 50.7s`
  - `OK    ia_principal  Falla solo el modelo principal 35 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 0 · pedidos 6 (dup 0) · cruces 0 · total 37.6s`
  - `OK    saldo         La IA rechaza la clave (401) 35 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 1 · pedidos 6 (dup 0) · cruces 0 · total 52.5s`
  - `OK    ia_colgada    La IA se cuelga sin responder 35 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 1 · pedidos 6 (dup 0) · cruces 0 · total 50.9s`
  - `OK    kapso         Kapso caído (503) 20 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 0 · pedidos 6 (dup 0) · cruces 0 · total 35.0s`
  - `OK    arm           ARM caído (503) 15 s · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 0 · pedidos 1 (dup 0) · cruces 0 · total 17.6s`
  - `OK    base          Reinicio brusco de PostgreSQL temporal · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 0 · pedidos 6 (dup 0) · cruces 0 · total 49.4s`
  - `OK    agente        El agente muere de golpe y vuelve · contestados 6/6 · reales_db 6/6 · pending 0 · max_aviso 0 · pedidos 6 (dup 0) · cruces 0 · total 50.9s`

## Pendiente (requiere decisión / permiso del dueño)

- **Fase 8.2 (`clientes_reales.py`)**: usa la API real de Claude con costo (tope 8 US$); no se ejecutó sin autorización explícita.
- **Fase 8.3 (Salida gradual)**: la realiza el dueño en número de prueba con `HECHOS_MODO=observar` y `SEGUIMIENTO_HORAS=0`.
- **Fase 9 (Panel del ARM, opcional)**: en el repositorio separado `/Users/larzekao/Desktop/Trabajo/Agente + ARM` (el agente funciona completo sin esta fase).
