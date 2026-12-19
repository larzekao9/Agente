# NOVA V2 — Remediación AUD-01 a AUD-08

Actualizado: 2026-12-19. Rama: `feat/nova-v2-provider`.
Base de trabajo: `eea510d0647c307e8295a93b5de78afd60678d50`.

## Resumen

La remediación se implementó en esta rama sin reconstruir el runtime existente. El
fence de privacidad, la consistencia de relaciones, el seguimiento provisional de
medios y la validación aislada de migraciones pasaron CI en PostgreSQL/pgvector
desechable. No se ejecutó la campaña definitiva de caos ni se usó el PostgreSQL local.
Los cambios están publicados en el PR draft #1, commit actual
de código validado `f51894d104701e763d2128f73b10ce12f830464d`.

| AUD | Resultado | Evidencia y limitación |
|---|---|---|
| 01 | Implementado y validado en CI | `privacy_version` monotónico por cliente/tenant, lock advisory común y rechazo de escrituras de checkpoint con versión obsoleta. |
| 02 | Implementado y validado en CI | Indexación y búsqueda detached validan la versión; la publicación staged vuelve a comprobarla. Pruebas concurrentes usan conexiones independientes y eventos/barreras. |
| 03 | Hallazgos externos abiertos | `uv audit --locked` reporta cuatro advisories en `orjson 3.13.0`, todos sin versión corregida disponible. No se suprimieron ni se alteró el lockfile. |
| 04 | Implementado y validado en CI | FKs compuestas exigen coincidencia tenant-cliente y tenant-conversación para checkpoints staged; la migración falla si detecta filas cruzadas anteriores. |
| 05 | Seguimiento implementado y validado en CI | Los objetos descargados se registran como provisionales y se promueven al crear su referencia durable. La limpieza solo cuenta candidatos en dry-run. |
| 06 | Workflow preparado; caos no ejecutado | Requiere confirmación literal `DISPOSABLE`, usa PostgreSQL efímero, bloquea servicios externos y conserva JUnit/log como artefactos. |
| 07 | Integridad reforzada; RLS/roles pendiente | Las restricciones de tenant se verifican en BD, pero las migraciones no crean roles de mínimo privilegio ni políticas RLS. El aislamiento sigue dependiendo de la aplicación y sus credenciales. |
| 08 | Validador integrado y ejecutado en CI | Comprueba downgrade destructivo rechazado, downgrade/reaplicación y reinicialización del schema de LangGraph en un proceso nuevo. Solo admite el PostgreSQL CI efímero. |

## Cambios de privacidad y concurrencia

- `customers.privacy_version` aumenta al olvidar datos; `turn_checkpoint_stages`
  conserva la versión con la que se creó cada stage.
- El orden compartido es fence de privacidad → lock de conversación → filas de
  conversación/inbox → stage/checkpoints. Los borrados masivos recorren conversaciones
  por ID ascendente.
- Indexación, escritura de vectores, memoria/contexto y publicación staged descartan
  trabajo si la versión cambió durante embeddings o procesamiento externo. El trigger
  de LangGraph rechaza las escrituras tardías al stage.
- `test_privacy_fence.py` cubre olvido mientras embeddings están bloqueados, escritor
  frente a olvido, búsquedas obsoletas, dos conversaciones y aislamiento. `test_checkpoint_stage.py`
  cubre versión obsoleta y carrera entre olvido y limpieza concurrente. Las barreras
  verifican esperas de locks mediante `pg_stat_activity`; ambas suites pasaron en CI
  con PostgreSQL/pgvector efímero.

## Hallazgos de dependencias

### NOVA

`uv audit --locked` finalizó con código 1 por cuatro advisories de `orjson 3.13.0`:

- CVE-2026-111189 — use-after-free en `orjson.loads()` con `memoryview` liberado.
- CVE-2026-120506 — heap buffer overflow en `orjson.dumps()` al cerrar arrays anidados.
- CVE-2026-111186 — heap buffer overflow al serializar cadenas seguidas de números.
- CVE-2026-111182 — colisiones hash capaces de sustituir claves de objetos JSON.

La auditoría no reporta versiones corregidas. Es transitiva; no se encontró uso directo
en NOVA. Se deja visible el hallazgo y no se cambia `uv.lock` a una versión especulativa.

### ARM

Auditoría de solo lectura de `larzekao9/ARM`, rama `feat/arm-v2-provider`, SHA
`48b71b1b5910005165e9cc974bbccfe2855ae84e`. `npm audit --omit=dev` terminó con código 1:
7 paquetes afectados en la cadena de `exceljs` (`exceljs` y seis dependencias), con dos
hallazgos de severidad alta y cinco moderada. La raíz directa es `exceljs@4.4.0`;
el lockfile contiene, entre otros, `unzipper@0.10.14`, `glob@7.2.3` y `uuid@8.3.2`.
Los advisories identificados son GHSA-2756-j7rr-9464 (`unzipper`), GHSA-c6wh-w8c3-cv3g
(`glob`) y GHSA-w5hq-g745-h8pq (`uuid`).

`exceljs` se usa para la importación/exportación de inventario. La inspección del ARM
auditado registra uso en memoria (`workbook.xlsx.load`/`writeBuffer`), no extracción de ZIP
a rutas del filesystem. El arreglo automático de npm propone un downgrade major a
`exceljs@1.7.0`; no se aplicó porque es incompatible y no se demostró una actualización
compatible segura para esta rama. ARM permanece intacto. Este análisis no equivale a
certificar ausencia de exposición ante archivos hostiles.

## Medios provisionales y recuperación

La migración `026_provisional_media_tracking` añade la tabla de marcadores y su lease.
El registro es específico de tenant y almacenamiento; una referencia durable elimina
el marcador en la misma transacción. `cleanup_provisional_media()` solo cuenta filas
antiguas, vencidas, no referenciadas y dentro de un límite. `dry_run=False` falla
explícitamente: aún no hay política de retención ni eliminación física aprobadas.

Persiste una ventana de fallo entre escribir el objeto en storage y guardar su marcador
provisional. No se afirma que el GC identifique ese caso ni que recupere objetos físicos.

## Validación realmente ejecutada

| Comando | Resultado |
|---|---|
| `uv run ruff check .` | PASS |
| `uv run ruff format --check .` | PASS, 294 archivos |
| `uv run mypy src` | PASS, 130 archivos |
| `uv run pytest tests/test_staged_runtime_unit.py -q` | PASS, 5 pruebas |
| Suite unitaria segura, excluyendo módulos que requieren `127.0.0.1:5433` y una aserción POSIX de permisos no compatible con NTFS | PASS, 917 passed, 36 skipped, 53 deselected |
| `uv audit --locked` | Hallazgo: 4 advisories de `orjson`, sin fixes reportados |

La primera CI post-push fue [50525355036](https://github.com/larzekao9/Agente/actions/runs/50525355036):
`arm-http-integration` pasó; `quality-and-tests` llegó a la integración PostgreSQL y
falló únicamente al limpiar el tenant sintético de
`test_privacy_erase_and_abandoned_cleanup_do_not_deadlock`, porque `operation_source`
no eliminaba sus filas de `audit_logs`. Se añadió esa limpieza antes de customers/tenants;
la corrida corregida pasó en [50525650870](https://github.com/larzekao9/Agente/actions/runs/50525650870),
en el commit `f51894d104701e763d2128f73b10ce12f830464d`. `quality-and-tests` y
`arm-http-integration` pasaron. Resultados: no integration 956 passed/24 skipped/53
deselected; PostgreSQL ordinario 35 passed/2 deselected; benchmark offline 59 passed +
18 subtests; eval gate 74 passed. También pasaron migraciones, validación de downgrade/
reaplicación/reinicio y pruebas privacy/checkpoint/media.

Una ejecución inicial de `pytest -m "not integration"` descubrió que varios tests
legacy sin marca integration intentan conectar a `127.0.0.1:5433`; ese servicio no está
disponible. También falló la expectativa POSIX `0o600` en NTFS y una prueba unitaria
detectó que su cursor fake no implementaba el nuevo `fetchone()`. Se corrigió el mock y
la suite staged focalizada pasó. La corrida segura final excluyó únicamente los casos
dependientes de esos entornos. No se inició ni se consultó el servicio PostgreSQL local.

No se ejecutaron localmente migraciones ni pruebas PostgreSQL, y no se inició la
campaña definitiva de caos. La CI remota desechable sí validó migraciones y pruebas
PostgreSQL. El workflow de caos aún solo existe en esta rama; GitHub requiere
que `workflow_dispatch` exista en la rama predeterminada. No se modificó `main` para
habilitarlo.

## Riesgos y límites abiertos

- Sin políticas RLS ni roles DB de mínimo privilegio verificados; la aplicación y las
  credenciales siguen siendo la frontera de aislamiento.
- `orjson` conserva cuatro advisories sin versiones corregidas reportadas.
- ARM conserva advisories transitivos en la cadena de `exceljs`; no se modificó su repo.
- La limpieza de media es exclusivamente dry-run y no cubre la ventana previa al registro.
- El runtime legado (`STAGED_TURN_RUNTIME=false`) mantiene la transacción larga durante
  llamadas externas; es solo una ruta de rollback controlado, no la opción recomendada.
- No se ejecutó caos, no se desplegó, no se tocaron bases habituales y no se cerraron
  Issues o PRs. El PR sigue draft y abierto; no se modificó `main`.
