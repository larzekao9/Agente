# NOVA V2 Benchmark Engine

## Alcance y referencias

El motor está diseñado para evaluación sintética local, no para producción. No
cambia `main`, `src/nova`, prompts comerciales, reglas de negocio ni ARM. No
ejecuta pagos ni modifica bases de datos existentes. La campaña descrita aquí
no se ejecutó durante esta implementación.

El perfil congelado fija:

| Dato | Referencia |
|---|---|
| NOVA V2 | `f2675c0c6e7da4189b4f7a10181e520df14b1f3e` |
| Árbol `src` | `9c7009eb74baba715796eab951ad9e54378eeb6c` |
| ARM | `48b71b1b5910005165e9cc974bbccfe2855ae84e` |
| Corpus | `professional-v1`, SHA canónico `f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5` |
| Cobertura | 30 escenarios, 61 turnos únicos, dos repeticiones (122 turnos) |
| Agente / embeddings | `qwen3:8b` / `bge-m3` |
| Ollama | `0.40.24` |
| Juez | `semantic-v1`, prompt SHA256 `4030837822feaaecfc8939150bbe5c57a2f5b64759d99b6e91aeed53d9d66436` |
| Hardware declarado | RTX 4060 8 GB, i5-13400, 16 GB RAM |

El hardware es una especificación declarada del perfil, no una detección o
atestación de la máquina que lo ejecute.

## Arquitectura y perfiles

- `s2-final` es la especificación congelada y no es ejecutable. Evita que una
  etiqueta histórica se confunda con permiso para generar tráfico.
- `s2-final-ollama` es el perfil de ejecución local. Acepta únicamente el corpus
  completo, sin filtros y exactamente dos repeticiones. Valida las huellas y el
  conteo del corpus, la versión local de Ollama, los modelos ya instalados, la
  revisión de ARM y el checkout congelado antes de iniciar la campaña.
- Los perfiles históricos (`s1-baseline`, `s2-guardrail` y
  `s2-agente11-local`) se conservan. Los perfiles históricos de proveedor ahora
  requieren autorización explícita y un límite de tokens antes de transmitir.
- El provisioner crea roles y bases nuevas, nunca reinicia ni elimina una base.
  El fixture de ARM se valida en modo de solo lectura (20 productos, 6 pedidos,
  5 clientes, 4 comprobantes y 3 ventas para `s2-final`); NOVA debe estar en
  `026_provisional_media`, con pgvector y sin mensajes inbox iniciales.
- Los hijos heredan una allowlist mínima de variables. Las claves de operación,
  ARM, Kapso y panel son sintéticas y se generan una sola vez por sandbox.
  Se conservan en runtime-secrets.json privado, nunca en manifiestos ni informes.
  Los campos secretos no entran al fingerprint.
- El generador programa conversaciones independientes con 1, 2, 4 u 8 workers
  (por defecto 2 en el lanzador). Cada worker conserva el orden de los turnos de
  su conversación. Las identidades sintéticas `01`–`99`, `chat_id`, tenant y
  bases son aislados; `00` queda reservado para abrir la sesión del simulador.
- La generación y el juez son fases distintas. `judge_benchmark.py
  --local-ollama` solo acepta loopback, usa un modelo distinto del agente, no
  descarga modelos y puntúa secuencialmente. Debe ejecutarse después de terminar
  o detener el proceso de generación.
- El comparador v2 exige mismo corpus, juez, rúbrica, fingerprint efectivo de
  modelos/configuración, commit ARM y fixture. Informa explícitamente cobertura
  incompleta; no asigna cero a los turnos ausentes.

## Preparación y comandos

Requiere aprobación operativa independiente antes de ejecutar preparación,
modelos o benchmark. El `--arm-dir` debe ser un checkout limpio e inmutable del
SHA ARM especificado; el checkout local adyacente puede no coincidir y el
provisioner debe rechazarlo. PostgreSQL debe ser una instancia desechable local
en `127.0.0.1:5433`, nunca una base habitual.

```powershell
$ArmDir = 'D:\ruta\al\checkout-ARM-48b71b1'
uv run python scripts\benchmark_sandbox.py --profile s2-final-ollama --arm-dir $ArmDir
```

La preparación crea recursos nuevos y ejecuta migraciones/fixture, pero no
inicia modelos. El ID aleatorio de sandbox se muestra en la salida. Tras
revisarlo y aprobar expresamente la inferencia local:

```powershell
$SandboxId = 'REEMPLAZAR_POR_EL_ID_DE_12_HEX'
uv run python scripts\benchmark_sandbox_run.py --profile s2-final-ollama --sandbox $SandboxId --arm-dir $ArmDir --repeats 2 --workers 2
```

No usar `--authorize-paid-calls` con el perfil Ollama. El comando preflight
comprueba Ollama `0.40.24`, `qwen3:8b` y `bge-m3`; no descarga modelos. El
preflight también genera una respuesta breve de calentamiento del modelo. Las
pruebas de CI usan transportes simulados y no alcanzan esta fase.

Para evaluar después de la generación con otro modelo ya instalado localmente:

```powershell
uv run python scripts\judge_benchmark.py data\benchmarks\benchmark-<run-id>.json --judge-model <modelo-local-distinto> --local-ollama --confirm-synthetic
```

Para comparar dos informes semánticos v2 completos:

```powershell
uv run python scripts\compare_benchmarks.py <informe-juez-historico.json> <informe-juez-actual.json> --mode runs
```

El comparador devuelve código distinto de cero cuando falta cobertura completa.
Un informe histórico anterior a v2 no se mezcla silenciosamente con uno v2.

## Seguridad, autorización y presupuesto

- `Ollama` agente y juez solo aceptan HTTP loopback en puerto `11434`; se
  desactivan proxies de entorno y redirecciones. En el hijo NOVA se fuerza
  `MODEL_PROVIDER=ollama`, se fijan los modelos y se vacían todos los campos
  `HOSTED_*`. No hay fallback a proveedor cloud en ese perfil.
- Las llamadas de pago se deniegan por defecto. Los perfiles históricos de
  proveedor y el juez cloud requieren `--authorize-paid-calls` y
  `--max-paid-tokens` positivo. El generador exige además `--workers 1`.
- **El límite implementado es de tokens reportados, no un límite monetario USD
  impuesto por el proveedor.** El consumo se conoce después de la respuesta; la
  llamada en vuelo puede rebasar el límite. Si no se reporta el consumo de una
  llamada de juez, el juez se detiene y no la reintenta automáticamente. No usar
  esta opción como control financiero estricto. BENCH-05 queda parcial hasta
  disponer de un límite de gasto real verificable.
- Los envíos al simulador solo usan el tenant `ferreteria-prueba`, números
  sintéticos reservados, `ARM_AI_ENABLED=0`, credenciales de canal vacías y
  bases/roles exclusivos. El observador ARM es read-only. Sus 15 tablas
  protegidas no equivalen a una certificación de todas las tablas o efectos
  transitorios.
- Con concurrencia, los snapshots se comparan a nivel de corrida, nunca se
  atribuye un cambio de estado a un turno concreto. Un cambio observado detiene
  nuevos envíos; los requests ya en vuelo pueden terminar.

## Persistencia y recuperación

- Cada informe se escribe en un temporal del mismo directorio, se sincroniza y
  se reemplaza atómicamente. Las filas se ordenan por repetición, escenario y
  paso, con independencia del orden de finalización.
- `consumed.json` continúa impidiendo reutilizar una base como sandbox nuevo.
  Solo permite reanudación contra el mismo perfil, sandbox, `run_id` e informe.
  `run.lock` se crea en modo exclusivo y se elimina únicamente después de
  confirmar el cierre de los servicios. Si queda un lock, no se elimina ni se
  considera stale automáticamente: verificar manualmente que su PID/servicios
  finalizaron antes de cualquier intervención.
- Antes de cada `POST`, el informe conserva la identidad y clave idempotente en
  `in_flight`. Solo se reutilizan turnos confirmados y estructuralmente válidos.
  Una interrupción/timeout durante el envío queda ambigua: esa conversación se
  marca y no se reenvía ni se continúa; otras conversaciones seguras pueden
  reanudarse. Si no puede comprobarse el resultado, detenerse y conciliar
  manualmente en el sandbox. No editar el informe para retirar la marca.
- Un fallo de worker detiene la planificación de conversaciones nuevas. Las
  conversaciones ya en vuelo pueden persistir su resultado; cualquier envío
  sin registro confirmado queda ambiguo. No se implementan reintentos
  automáticos del agente.

## Métricas e informes

Los informes v2 registran modelos configurados y observados, configuración
filtrada de secretos, fingerprints de configuración/runtime/corpus/rúbrica,
SHA del checkout y ARM, fixture, tenant, IDs sintéticos, rutas, fallback,
tokens de prompt/completado, latencia por turno, percentiles p50/p95/p99,
throughput, número de workers, errores, reintentos (cero automáticos) y
duración acumulada. El juez registra su modelo, endpoint local, tokens reportados
y resultados estructurados.

Las notas semánticas son juicios del modelo, no una certificación de exactitud,
seguridad, autorización comercial o ausencia de escrituras. La evaluación
histórica requiere idénticos corpus, prompt, juez y configuración verificada; el
comparador señala cobertura incompleta y no hace inferencias estadísticas.

## Recuperación y limitaciones pendientes

- No se ha ejecutado inferencia, juez ni benchmark definitivo en esta
  implementación. Tampoco se han creado bases, descargado modelos o modificado
  ARM.
- La migración/fixture se valida por contrato en pruebas offline. El job
  `arm-http-integration` de CI pasó contra ARM
  `48b71b1b5910005165e9cc974bbccfe2855ae84e`, incluyendo migraciones en PostgreSQL
  desechable y el contrato HTTP real del adaptador (run
  [50532728782](https://github.com/larzekao9/Agente/actions/runs/50532728782)).
- No se dispone aquí de informes fuente v2 ni de evidencia suficiente para
  ejecutar una comparación histórica real del runtime previo contra NOVA V2 con
  la configuración exacta. La comparación estricta v2 está implementada, pero
  BENCH-14 no se declara completo hasta aportar ambos informes y su procedencia.
- El checkout ARM local debe verificarse y no se cambia para ajustarlo al pin.
- El coste USD no puede acotarse estrictamente con los tokens reportados; BENCH-05
  parcial, como se indica arriba.
- Workers 4/8 pueden saturar VRAM en el hardware objetivo. Solo se ofrecen como
  opciones; no se afirma rendimiento antes de medir. El juez se serializa para
  reducir competencia por VRAM.
- Si una interrupción deja `run.lock` con procesos no verificables o un envío
  ambiguo que no pueda conciliarse, la corrida se detiene; no se relanza a ciegas.

## Estado BENCH-01 a BENCH-16

| Requisito | Estado de implementación / evidencia |
|---|---|
| BENCH-01 `s2-final` congelado | Implementado; especificación no ejecutable, con referencias y cobertura fijas. |
| BENCH-02 sandbox NOVA V2 y claves sintéticas | Implementado; configuración confinada a procesos sandbox y AES sintético. |
| BENCH-03 migraciones, fixtures y adaptador ARM | Implementado; validación offline y job ARM real en CI aprobados. |
| BENCH-04 modelos, config, fingerprints y tokens | Implementado en informes v2; tokens provienen de trazas reportadas. |
| BENCH-05 autorización y presupuesto | Parcial: autorización y presupuesto de tokens con parada entre llamadas; sin tope USD estricto. |
| BENCH-06 corpus y rúbrica | Implementado; SHA corpus y semantic-v1 fijados y probados. |
| BENCH-07 tests sin llamadas externas | Implementado; MockTransport/simulaciones y gate CI sin claves cloud. |
| BENCH-08 procedimiento reproducible | Implementado en este documento; ejecución real pendiente de aprobación. |
| BENCH-09 `s2-final-ollama` | Implementado; no ejecutado. |
| BENCH-10 orquestación async por conversaciones | Implementado; orden secuencial por conversación y concurrencia simulada probada. |
| BENCH-11 `--workers` 1/2/4/8, default 2 | Implementado y validado. |
| BENCH-12 juez semántico Ollama independiente | Implementado y probado con respuestas simuladas; no se ejecutó modelo. |
| BENCH-13 comparación histórica/actual comparable | Comparador v2 estricto implementado; evidencia de informe fuente real pendiente. |
| BENCH-14 persistencia/reanudación/duplicados | Implementado para filas válidas; ambiguos nunca se reenvían. |
| BENCH-15 percentiles, throughput, tokens, errores y duración | Implementado en informes v2; no hay resultados reales aún. |
| BENCH-16 aislamiento y atribución de estado | Aislamiento sintético y snapshots agregados implementados; no se atribuyen cambios bajo concurrencia. |

### Corrección BENCH-BUG-01 a 04 (2026-12-19)

Base: `d793ed6016264d0f2cfcfae4009fe2e3c99f1070`. RED publicado:
`436f444345843350a4441300536c549419803b72`. Rama
`fix/s2-benchmark-crypto-resume`. Solo scripts, pruebas y este documento.

- Identificador alfanumérico `benchv1`: el protector real de NOVA rechazaba
  `bench-v1`. RED focalizado contra el código anterior: error
  `Invalid or missing operation encryption configuration`; con identificador
  corregido aisladamente, recrear la clave producía `InvalidTag` al abrir un
  sobre anterior. No se ejecutó el benchmark para reproducirlos.
- El provisioner nuevo crea exclusivamente `runtime-secrets.json` por sandbox.
  Contiene seis valores sintéticos aleatorios (clave AES, token ARM, dos secretos
  de panel, secreto de eventos y secreto Kapso). El modo POSIX es 0600; en Windows
  se establece y comprueba una DACL exclusiva del usuario antes de escribir.
  El archivo de conexiones nuevo también se crea con permisos privados antes de
  escribir. Son archivos privados en texto claro, no una bóveda cifrada. No
  copiarlos a Git, informes, logs compartidos ni adjuntos.
- Antes de cualquier consulta al modelo o arranque de servicios se valida el
  archivo, versión, ID, claves y permisos; se usa el protector real para sellar
  y abrir un mensaje sintético. Se valida asimismo la configuración de los hijos.
  No se regeneran claves en el runner. Los tokens y secretos de panel/eventos/Kapso
  se mantienen entre arranques; credenciales PostgreSQL siguen en connections.json,
  la contraseña administrativa no se guarda; los perfiles locales no leen .env.
  Los perfiles históricos de pago siguen requiriendo autorización y configuración
  externa existente; no se duplica esa API key en el sandbox.
- Resume exige la huella de continuidad privada de las seis credenciales en
  consumed.json, además de los controles existentes del informe y del checkout.
  No es una firma frente a un atacante local con acceso de escritura a ambos
  archivos. Se valida la identidad/tenant de las bases y las migraciones/pgvector.
  Los conteos de negocio e inbox pueden variar después de una ejecución; se
  conserva la verificación inicial para el fingerprint del informe. Una ejecución
  nueva sigue exigiendo fixture limpio. No se cambia la política de envíos
  ambiguos ni se repiten envíos no confirmados.
- Los sandboxes anteriores a esta corrección (incluido 22234eee22fa) no pueden
  adquirir retroactivamente la clave original mediante una regeneración.
  El runner falla cerrado si falta el archivo o si el consumido no tiene su
  huella original; conservar bases, informe y logs. Incluso los anteriores no
  consumidos necesitan un sandbox nuevo; no se los migra automáticamente.
  No cambiar el checkout entre preparación y resume.

**Evidencia offline real:** seis pruebas del archivo
`scripts/test_benchmark_sandbox_secrets.py` pasaron con Python 3.12 y el
protector AES-GCM real, sin dobles de criptografía. Se intentó ejecutar las tres
suites: faltaba psycopg en el entorno de trabajo y no se pudo instalar. Con un
módulo psycopg temporal de prueba que prohíbe cualquier conexión real (no
incluido en el repo), pasaron 44 tests de las tres suites; se excluyó
`test_variant_source_is_the_exact_git_tree` porque el checkout parcial no
contiene el objeto Git histórico a8feab9f. No equivale a una ejecución de
regresión completa con dependencias reales. Compilación Python y diff --check
correctos. Pendientes: suite real con uv --locked, ACL NTFS y smoke/resume
integrado con PostgreSQL/Ollama en un sandbox nuevo (solo con aprobación).
No se ejecutó benchmark completo, no se tocó src, ARM, corpus ni ninguna base.

Comando offline a ejecutar en un checkout completo de la rama (no provisiona
bases, no llama al modelo):

```powershell
uv run --locked python -m pytest scripts/test_benchmark_sandbox.py scripts/test_benchmark_sandbox_run.py scripts/test_benchmark_sandbox_secrets.py tests/test_operation_protection.py -q
```

### Validación Windows del GREEN (2026-12-19)

Evidencia aportada por el operador: salida PowerShell de D:\Agente, rama
sincronizada con origin, HEAD d90600cac2d6dcc10008df2beaf35759d73990d1.
Python 3.13.18, pytest 9.2.0, plataforma win32, dependencias reales mediante
uv --locked. Comando offline anterior (con -v): 53 passed, 1 skipped,
24 subtests passed in 13.57s. Cero fallos. La omisión corresponde a
test_private_permissions (POSIX mode test). Las pruebas de creación/reapertura
privada, continuidad de las seis credenciales, preflight real, rechazo de
credenciales ausentes/corruptas y árbol Git histórico pasaron. La ruta NTFS
de creación y lectura se ejercitó; queda pendiente inspección independiente
de DACL y prueba negativa de permisos ampliados. No equivale a resume E2E
ni a una ejecución de CI. Esta evidencia sustituye la limitación anterior
de dependencias simuladas para estas cuatro suites.

### Protocolo de aceptación integrado (propuesto, no ejecutado)

La aprobación documental no autoriza aprovisionamiento ni inferencia.
Cada fase requiere autorización operativa separada. No Docker, no servicios
cloud, no cambios a src, ARM, corpus, bases existentes ni sandboxes históricos.

1. Gate de entorno: confirmar instancia PostgreSQL 16 desechable y exclusiva
   de laboratorio en 127.0.0.1:5433 (no basta que sea local), pgvector,
   puertos 3100/8100 libres, checkout limpio, ARM exacto
   48b71b1b5910005165e9cc974bbccfe2855ae84e, árbol src
   9c7009eb74baba715796eab951ad9e54378eeb6c. No tocar PG18:5432.
   Verificar Ollama 0.40.24 y modelos existentes qwen3:8b y bge-m3 sin
   descargas ni generación. Registrar versiones y SHA, no secretos.
2. Gate NTFS sin bases ni modelos: usar directorio temporal nuevo, crear y
   reabrir credenciales con las funciones reales del módulo
   benchmark_sandbox_secrets; inspeccionar Get-Acl de runtime-secrets.json
   y un connections.json sintético escrito con write_private_json.
   Esperar propietario SID actual, DACL protegida, una sola regla Allow
   FullControl para dicho SID. En una copia temporal de prueba, ampliar
   permisos y verificar rechazo de lectura; nunca hacerlo sobre un sandbox
   real. No imprimir contenido, claves, contraseñas ni digest. Conservar
   únicamente resultado booleano y evidencia de permisos sin datos personales.
3. Smoke: diseñar primero un harness diagnóstico independiente en scripts/
   con pruebas offline, sujeto a revisión y aprobación de implementación.
   No usar --limit/--group con s2-final-ollama: exige 30 escenarios y dos
   repeticiones; tampoco usar perfiles históricos de pago como atajo.
   El harness deberá usar el provisioner, preflight, configuración y
   procesos reales del runner, con un sandbox nuevo exclusivo de diagnóstico
   y un plan mínimo sintético explícito, sin alterar el corpus oficial.
   No producir un informe que se confunda con el benchmark final.
   Tras aprobarlo y confirmar el gate de entorno, provisionar un sandbox
   nuevo; comprobar fixture 20/6/5/4/3, migración 026_provisional_media,
   inbox vacío, archivos privados y ausencia inicial de consumed.json y
   run.lock. No reutilizar 22234eee22fa. Arrancar servicios loopback,
   comprobar salud y ejecutar una operación protegida sintética de handoff
   con destino simulado, sin canal externo. Verificar respuesta, registro
   durable y ausencia de mutaciones comerciales no autorizadas.
4. Resume: el harness debe ejercitar el mismo camino de persistencia y
   recuperación del motor real, no solo reiniciar un proceso. Preparar dos
   conversaciones independientes y una interrupción controlada tras una
   respuesta persistida y antes de enviar la siguiente; detener servicios
   y confirmar ausencia de listeners y lock antes de reanudar el mismo
   informe, sandbox, perfil, checkout y run ID. Comprobar continuidad de
   credenciales y fingerprint sin exponer valores, apertura de un sobre
   anterior con el protector real, conservación de turnos ya completados,
   ejecución exclusiva de pendientes seguros y ausencia de duplicados
   mediante identificadores de idempotencia y registros durables.
   En un caso separado de diagnóstico, simular envío ambiguo y comprobar
   que no se reenvía ni continúa esa conversación. No borrar locks a ciegas.
5. Criterios de parada: ACL inválida, clave ausente/cambiada, destino no
   local, discrepancia de SHA/fixture, HTTP 500, operación duplicada,
   mutación comercial inesperada, servicio residual o reporte inconsistente.
   Preservar logs e informes redactados, bases y sandbox; no regenerar
   secretos ni reintentar envíos ambiguos. Registrar PASS/FAIL/BLOCKED
   por criterio y comandos efectivos. No ejecutar juez ni campaña final.
6. Gate final: revisar evidencias de smoke/resume y regresiones, solicitar
   aprobación independiente para benchmark oficial en otro sandbox nuevo.
   No merge ni cierre de Issues por este protocolo.

Estado: regresión Windows aprobada; inspección NTFS independiente pendiente;
harness diagnóstico aún no implementado; smoke y resume E2E no ejecutados.

### BENCH-BUG-05: handoff no debe detener otras conversaciones (2026-12-19)

Evidencia del operador: informe c51a07b957e7, sandbox 1a3f3c8e2aef, HEAD
bc4115092071e2fa7f06cbc987b6b6a0189ff433. 4/122 turnos registrados y exitosos
en transporte; 0 errores, 0 ambiguos, 15 tablas protegidas de ARM sin cambios
observados, 1 conversación completa, 1 stopped, 58 not_started. Logs HTTP 200,
incluido pedirPersona. La regla anterior en benchmark_sim.py (627–629)
activaba stop_event también para handoff; el resume anterior (460–462)
trataba el handoff como stopped.

- Handoff con transporte OK termina solo la identidad afectada; no se simula
  respuesta humana ni se reabre el chat. Las demás identidades continúan.
  Cada resultado de conversación registra expected_turns, recorded_turns y
  omitted_turns (paso, caso, motivo); status handoff distingue el cierre local.
  Un handoff en el último turno no reduce cobertura. Si quedan turnos omitidos,
  el informe sigue partial y el código de salida sigue siendo 1; no se fabrican
  filas, no se altera expected_turns, ni se asigna una nota automática de cero.
  campaign_exhausted distingue que se agotaron los caminos seguros del plan.
- Transporte no confirmado, ambigüedad, integridad y presupuesto conservan la
  parada global; se comprueba stop_event también después de validar sesión,
  antes de registrar un envío en vuelo. Los envíos ya en curso pueden terminar.
  Resume no vuelve a enviar turnos registrados ni conversaciones ambiguas;
  los handoffs previos se clasifican a partir de las filas, no del antiguo
  estado stopped. Se valida que filas y cobertura correspondan al plan original.
- NOVA-BUG-01 (identificador provisional; pendiente funcional, no Issue cerrado):
  consulta_doble_2 pregunta cómo funciona la atención humana el domingo, sin
  solicitar derivación. La regla handoff_keyword produjo deterministic:handoff
  y llamó pedirPersona. Es un falso positivo de intención, no un fallo de
  cifrado ni del modelo generativo. No se modifica src ni ARM; registrar y
  evaluar en la fase semántica. saludo_contexto_2 también omitió distinguir
  atención automatizada 24 h y horario humano. No es evaluación del juez.
- Resume del run c51a07b957e7: el checkout estricto impediría reanudar tras
  cambiar scripts. Se añade una opción explícita
  --allow-bench-bug-05-resume exclusiva para s2-final-ollama, desde la base
  bc41150, con informe v2 parcial coincidente, ancestro comprobado y diff
  limitado a scripts de esta corrección, sus pruebas y este documento.
  Continúan las verificaciones de checkout limpio, identidad del sandbox,
  consumed.json, credenciales/ACL originales, fixture, baseline de ARM, plan y
  huellas. No se reescribe manifest ni consumed ni las huellas del informe;
  resume_checkouts registra el checkout nuevo conservando local_checkout.
  La opción no autoriza otras migraciones ni resume de un informe error.
  El operador debe revisar el diff antes de usar la opción. Se recalcularon
  offline y coincidieron las huellas de runtime, fixture inicial, configuración
  efectiva y modelos del informe aportado; también se comprobó el corpus.
  No se accedió a sus bases ni archivos privados, por tanto el resume real
  sigue condicionado a los gates del lanzador; no se declara aprobado E2E.

RED: 4 pruebas del scheduler con HTTP/observador simulados, 2 fallaron
por la parada global y 2 protecciones críticas pasaron. Commit
ca80edf82306874e5d87fa0f7d46a485e8146435.
GREEN: 10 pruebas nuevas y 44 regresiones existentes pasaron (54 total);
Python 3.12, unittest, módulo temporal psycopg que prohíbe conexiones reales
por falta de la dependencia. HTTP y snapshots simulados, no se ejecutó
inferencia. Se excluyó test_variant_source_is_the_exact_git_tree por no
disponer del objeto Git histórico en la copia parcial. Compilación y
diff --check correctos; suite real de Windows y resume E2E pendientes.
No merge, cierre de Issues ni ejecución de benchmark en esta implementación.

Validación Windows offline, antes de cualquier resume:

```powershell
uv run --locked python -m pytest scripts/test_benchmark_handoff.py scripts/test_benchmark_sandbox.py scripts/test_benchmark_sandbox_run.py scripts/test_benchmark_sandbox_secrets.py tests/test_operation_protection.py -v
```

Solo tras validar regresiones y autorizar inferencia, con PostgreSQL de
laboratorio disponible y puertos libres, mantener el mismo sandbox e informe:

```powershell
uv run --locked python scripts/benchmark_sandbox_run.py --profile s2-final-ollama --sandbox 1a3f3c8e2aef --arm-dir D:\ARM --repeats 2 --workers 2 --resume-report data/benchmarks/benchmark-c51a07b957e7.json --allow-bench-bug-05-resume
```

Si un gate falla, detenerse y preservar el sandbox. No editar huellas, claves,
marcadores o informe para forzar el camino. Esta operación continuaría el
benchmark oficial, no es una prueba offline ni se ejecutó aquí.

## BENCH-BUG-06 — conservación del consumo del juez cloud

Evidencia Windows comunicada por el operador para `c51a07b957e7`:
el benchmark original quedó completo (122/122, cero errores/reintentos, sin
cambios observados en las 15 tablas protegidas de ARM). El primer intento de
juez Claude Sonnet 4.6, etiqueta `sprint2-ollama-final`, devolvió
`provider_invalid_json` en `aclaracion_uso_1`, 0 calificados y 0 tokens
reportados. El consumo real de esa llamada **es desconocido**. No se dispone
del cuerpo del proveedor; no se afirma que la causa fuera un fence Markdown.

El cliente compartido validaba el JSON antes de devolver el sobre Responses,
perdiendo su uso si el texto no era JSON válido. El juez cloud solicita el
mismo payload JSON (sin herramientas, store=false, stream=false) usando
`ResponsesClient.request`, extrae los contadores del sobre antes de validar el
contenido y mantiene las validaciones de respuesta completada y de bloques
de salida. Acepta únicamente un objeto JSON puro o envuelto por un único fence
Markdown integral, rechaza texto adicional, claves duplicadas y veredictos
fuera del esquema. No persiste cuerpos brutos ni modifica la rúbrica
`semantic-v1`/SYSTEM. Los errores de formato con uso válido se contabilizan y
pueden continuar según la política previa; los fallos de transporte y uso
ausente, booleano o inválido detienen la campaña. Incluso un veredicto válido
sin ambos contadores se rechaza. Resume de un intento con consumo ambiguo
(incluso una nota previa sin uso verificable) falla antes de nuevas llamadas.
No se modifica el cliente compartido, el juez Ollama ni el corpus.

- RED: [17e9e834](https://github.com/larzekao9/Agente/commit/17e9e8342b8d5c0467272bcdcab746fdcfedab64).
  Las siete pruebas nuevas fallaron (11 fallos y 6 errores contando subtests).
- GREEN: [1d38ac60](https://github.com/larzekao9/Agente/commit/1d38ac600ebb39a7fdcc3799756e74dfa63c180b).
  7/7 pruebas nuevas y 22/22 combinadas con el juez histórico, offline sobre
  Python 3.12 y httpx MockTransport. psycopg no está instalado en este entorno;
  únicamente para importar la constante del sandbox se usó un sustituto
  fail-fast que impide conectar a bases. Compilación Python correcta. No se
  ejecutó ningún proveedor real, modelo, benchmark ni consulta SQL.

Validación Windows pendiente:

```powershell
uv run --locked python -m pytest scripts/test_benchmark_judge_paid.py scripts/test_judge_benchmark.py -q
```

Conservar el informe fallido original. No se permite reanudarlo ni editar su
contador: no hay consumo verificable y cero tokens reportados no significa
cero coste. Tras reconciliar esa llamada en el proveedor y aprobar una nueva
evaluación de pago, usar otra etiqueta y comenzar por **un único turno**
(la primera solicitud fallida), con el presupuesto acumulado aprobado para
el nuevo intento. Ejemplo, solo con aprobación explícita de 200000 tokens:

```powershell
uv run --locked python scripts/judge_benchmark.py data/benchmarks/benchmark-c51a07b957e7.json --judge-model claude-sonnet-4-6 --label sprint2-ollama-pilot-v2 --limit 1 --authorize-paid-calls --max-paid-tokens 200000 --continue-on-error --confirm-synthetic
```

Si el piloto califica con consumo válido, podrá retomarse mediante
`--resume-from` apuntando al nuevo informe piloto, sin `--limit`, con etiqueta
nueva y el mismo presupuesto acumulado. Si el consumo es ambiguo, no se
reintenta. La validación real del proveedor sigue pendiente.

## BENCH-ENH-01 — proveedor alternativo Nodus Route

Auditoría pública: [endpoints](https://nodusroute.cloud/docs#endpoints),
[modelos](https://nodusroute.cloud/docs#models),
[opciones](https://nodusroute.cloud/docs#options),
[errores](https://nodusroute.cloud/docs#errors) y
[facturación](https://nodusroute.cloud/docs#token-passes).
La documentación anuncia `https://nodusroute.cloud/v1`,
`claude-sonnet-4-6`, Responses y Chat Completions, Bearer API key, y velocidad
Standard (1x) o Priority (5x). No se verificó su contrato mediante inferencia.

### Configuración privada y selección

El juez cloud lee exclusivamente `.env` local (gitignored, sin interpolación).
Añadir manualmente **solo** estas variables para Nodus, sin cambiar HOSTED_*:

```dotenv
JUDGE_PROVIDER=nodusroute
JUDGE_API_MODE=responses
NODUS_BASE_URL=https://nodusroute.cloud/v1
NODUS_API_KEY=
```

Completar la clave localmente, nunca enviarla por chat ni incluirla en Git.
El modelo se selecciona explícitamente con `--judge-model`; los flags
`--judge-provider` y `--judge-api-mode` tienen precedencia sobre .env.
Sin configuración nueva se conserva MWAPI/Responses con sus variables
históricas HOSTED_*. Ollama permanece en `--local-ollama` sin credenciales
cloud ni presupuesto de pago. No se permite fallback automático. La base
URL tiene allowlist exacta; las claves no se comparten. Nodus usa timeout
60 s y límite de salida propuesto 1024 (max_output_tokens en Responses,
max_tokens en Chat); no se añade ninguna dependencia o modificación a src.

Responses conserva la ruta de validación BENCH-BUG-06. Chat Completions
normaliza prompt_tokens/completion_tokens al contrato input_tokens/output_tokens,
verifica total_tokens cuando existe y no acepta respuestas truncadas o con
llamadas a herramientas. Ambos solicitan JSON, aceptan un fence integral
y validan la misma rúbrica semantic-v1. Los campos concretos de JSON mode
y max_output_tokens de Nodus Responses no constan plenamente en la guía;
también debe probarse response_format en Chat. Ante rechazo no se cambia a
otro protocolo automáticamente. Se envía X-Nodus-Speed: standard, se
rechaza cualquier multiplicador informado distinto de 1 y se requiere
coincidencia del modelo devuelto. La ausencia de metadatos de facturación
no certifica Standard ni coste cero: Responses no documenta la misma
telemetría que Chat. No se guardan cuerpos crudos, etiquetas de pases ni
IDs de grants. Billing contiene únicamente escalares conocidos y validados
si llegan; vacío significa desconocido. Los IDs de respuesta se restringen
a formatos permitidos. Los HTTP no exitosos se clasifican por estado,
sin inventar consumo ni reproducir detalles privados; no se reintentan.

Para control real, el operador debe revisar/crear clave dedicada a Sonnet,
bloquear velocidad Standard y elegir explícitamente modo de saldo
(pass_only si no quiere débito USD, never si solo créditos), con el límite
correspondiente a cada modalidad. No se configuró ninguna cuenta ni clave
remotamente. El límite local sigue siendo de tokens reportados, no un cap USD.
El proveedor puede ignorar la velocidad solicitada si la clave está bloqueada.
Confirmar modelo, velocidad y cargo en Usage & Logs antes de ampliar la evaluación.

### Procedencia y recuperación

Cada informe cloud nuevo incluye proveedor, endpoint, protocolo y hash de
configuración efectiva no secreta. Se guarda in_flight antes de enviar una
solicitud pagada y se limpia junto con su fila y consumo mediante escritura
atómica del informe. Un informe anterior con envío ambiguo, consumo desconocido,
configuración/protocolo/proveedor distintos o sin la identidad cloud nueva no
puede reanudarse. No se modifica el informe fallido MWAPI de c51a07b957e7.
Comparación runs rechaza identidades distintas; dos informes legacy sin
identidad todavía pueden compararse bajo las reglas históricas, pero se
marca procedencia no verificada. La comparación judges conserva la posibilidad
de comparar proveedores sobre un informe fuente idéntico. La calibración
incorpora identidad del juez sin alterar su fixture o rangos de referencia.

### Evidencia y validación

- RED: [b2da3737](https://github.com/larzekao9/Agente/commit/b2da37373ef14d0d0e02d326a0e126a6434b469a),
  8 pruebas de aceptación originales; 9 fallos contabilizando subtests.
- GREEN: [4d6b9d24](https://github.com/larzekao9/Agente/commit/4d6b9d24b243e0b0b721732147e612ff6e6d3ee8).
  11 pruebas nuevas incluyendo errores HTTP, redirecciones, timeout, uso
  inconsistente, protección de claves, selector y resume.
  100 pruebas offline combinadas aprobadas en Python 3.12 con MockTransport.
  Se omitió test_variant_source_is_the_exact_git_tree porque el entorno es una
  copia parcial sin objetos históricos Git; test_operation_protection no pudo
  importar pytest (no instalado). psycopg tampoco está instalado: se usó
  sustituto fail-fast solo para imports, prohibiendo conexión a base. La
  referencia de calibración original se obtuvo por GitHub para las pruebas,
  sin cambios. Compilación Python correcta. Sin inferencias, cuentas, bases,
  corpus, sandboxes o informes existentes alterados.

Windows (regresión local sin API):

```powershell
uv run --locked python -m pytest scripts/test_judge_providers.py scripts/test_judge_benchmark.py scripts/test_benchmark_judge_paid.py scripts/test_compare_benchmarks.py scripts/test_calibrate_judge.py -q
```

Después de validar Windows, revisar el informe sintético local y reconciliar
el cargo previo de MWAPI. Solo con autorización independiente de una llamada
de pago y presupuesto elegido, probar un turno nuevo; no reanudar el informe
MWAPI fallido. Ejemplo con presupuesto propuesto de 200000 tokens, no ejecutado:

```powershell
uv run --locked python scripts/judge_benchmark.py data/benchmarks/benchmark-c51a07b957e7.json --judge-provider nodusroute --judge-api-mode responses --judge-model claude-sonnet-4-6 --label sprint2-nodus-pilot --limit 1 --authorize-paid-calls --max-paid-tokens 200000 --confirm-synthetic
```

Si Nodus Responses falla, conservar el informe y reconciliar su uso antes
de aprobar otro piloto con `--judge-api-mode chat-completions` y otra etiqueta.
Si el piloto devuelve un veredicto válido con tokens verificables y el panel
confirma velocidad/saldo, calibrar el juez con la referencia vigente y solo
entonces autorizar una evaluación mayor. Resume usa el nuevo piloto, mismo
proveedor/protocolo/modelo/presupuesto, etiqueta nueva y sin --limit.
No se afirma comparabilidad histórica ni cierre del Sprint 2.

## BENCH-ENH-02 — auditoría complementaria independiente

Ver [BENCH-ENH-02](BENCH-ENH-02.md): contrato offline, evidencia RED/GREEN,
procedencia, limitaciones y protocolo Windows para los informes originales.
No cambia semantic-v1 ni califica de nuevo los informes históricos.
