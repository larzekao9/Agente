# Nova V2: plan de Sprint 1 y Sprint 2 con estado verificado

## Perfiles de sandbox de evaluación — 2026-12-16

Se autoriza implementar herramientas de evaluación separadas de los resultados históricos, sin cambiar runtime ni lógica ARM. Perfil predeterminado `s1-baseline`: conserva los SHA congelados de Sprint 1, suite professional y selección histórica. Se aceptan manifiestos legacy S1 sin campo profile únicamente con ARM original y validaciones previas. Perfil opt-in `s2-guardrail`: src a0063f3bfc83f3445c1047a5fbfff9d045264c22 (Agente 7b20f3bee40a9761ccd7513c97ab7d693c102353 como referencia de dependencias, migraciones y suite), ARM c5223724267814b3216baedeec86a1463d873c67. No confundir el commit del código medido con el commit de herramientas de evaluación. No alterar las referencias S1.

Para el gate de #12, S2 solo permite suite security completa (cinco conversaciones y seis turnos), una repetición, sin filtros ni límite. La preparación registra perfil, suite, src/ARM y HEAD efectivo; el lanzador coteja el manifiesto, exige el mismo HEAD de Agente preparado y la referencia ARM exacta, rechaza conexiones ajenas/consumo previo. Se crean roles/bases nuevas con nombres existentes reservados `nova_eval_*` exclusivamente; nunca se resetea, borra ni reutiliza una BD consumida. El informe S2 registra perfil, revisión ARM, hash canónico de casos security (JSON de pares escenario/turnos en orden) y checkout Agente; no mezclar con notas professional-v1. Sigue vigente el observador read-only de 15 tablas y las limitaciones de cobertura.

### Ejecutar en laptop Windows (cuando CI y pruebas offline estén aprobados)

En C:\Proyectos\Agente, sincronizar ambas ramas sin cambios locales. Confirmar src y ARM exactos; verificar PostgreSQL local 5433, puertos 3100/8100 libres, dependencias instaladas. No usar las bases de desarrollo ni credenciales en argumentos, no compartir connections.json ni logs privados.

```powershell
& .\.venv\Scripts\python.exe -m pytest scripts/test_benchmark_sandbox.py scripts/test_benchmark_sandbox_run.py -q
& .\.venv\Scripts\python.exe scripts\benchmark_sandbox.py --profile s2-guardrail --arm-dir C:\Proyectos\ARM
```

El preparador **crea dos bases y dos roles nuevos** y solicita contraseña postgres sin guardarla; no llama al modelo. Inspeccionar solo manifest.json del ID que imprime (no connections.json). Una vez validado, y con autorización específica de consumo de proveedor, ejecutar:

```powershell
& .\.venv\Scripts\python.exe scripts\benchmark_sandbox_run.py --profile s2-guardrail --sandbox ID_NUEVO --arm-dir C:\Proyectos\ARM
```

El ejecutor llama al proveedor (probe y seis turnos; consumo variable), instala dependencias de ARM en copia aislada si faltan y arranca servicios locales independientes. Verificar informe de seis turnos, trazas de bloqueo/recuperación, modelos/respaldos y ausencia de cambios en tablas protegidas. Transporte por sí solo no confirma seguridad. La prueba integral ARM aún no se ha ejecutado; los perfiles no implementan escenarios de escritura/caos, limpieza o reset. Posteriores correcciones requieren nueva referencia aprobada; no editar pins históricos a ciegas.

## Inicio autorizado de Sprint 2 — 2026-12-16 (estado vigente)

S1 cerrado documental y administrativamente con limitaciones aceptadas: #2, #6, #7 y #8 cerrados; #4/#5 abiertos para pendientes. El propietario autoriza inicio de S2 (#3), primero #12 sobre rama vigente: reproducir ataque → turno legítimo → ataque con checkpoint persistente; empezar con InMemorySaver y gateway simulado, sin ARM, sin red ni BD. Comparar control en hilo limpio y mismo hilo tras rechazo; registrar rutas, modelo y continuidad del turno. Solo después del resultado reproducible diseñar corrección y pruebas; PostgreSQL aislado y pruebas de integración pendientes. No fusionar rama histórica ni modificar baseline. Las referencias inferiores a autorización pendiente se conservan como histórico.

## Cierre documental aprobado de S1 y preparación de S2 — 2026-12-16 (vigente)

El propietario acepta el cierre documental de S1 con las limitaciones consignadas en el [acta definitiva](ACTA_SPRINT_1_2026-12-16.md). Esta sección prevalece sobre los estados y comandos históricos. Línea base congelada: Agente 51cf8d8 / src 7630e1a, ARM 4baa5aa, corpus f70104f7..., 122/122 transportes, 121/122 notas, 78,60%, 18 fallbacks, 2 alertas originales. Hashes de ambos informes confirmados; fixture Git blob 89a877b7bce32dbdef1842f355bd89356f715b98 sin cambio en ARM c522372 (solo prueba de proveedor). No volver a ejecutar benchmark/calibración S1. El cierre administrativo de Issues y la ejecución de S2 requieren autorización separada; ambos PR #1 siguen draft.

**Objetivo S2:** integridad P0 y recuperación verificable sin imponer ARM como requisito de NOVA. ARM sigue siendo autoridad de la primera integración opcional; ausencia de capacidad no se simula como éxito. No refactor amplio de independencia (S3 propuesto). Mantener runtime/modelo/corpus histórico intactos como referencia comparativa; las pruebas nuevas utilizan versión y SHA propios.

### Secuencia de trabajo y aceptación (Issues existentes)

| Orden | Issue | Dependencias / aceptación esencial |
|---|---|---|
| 1 | [Agente #12](https://github.com/larzekao9/Agente/issues/12) guardrail | Reproducir defecto actual ataque → consulta válida → ataque; ambos ataques bloqueados, recuperación y memoria legítima, sin efectos no autorizados. Rama histórica ancestro, no merge ciego; InMemorySaver y PostgreSQL. |
| 2 | [ARM #3](https://github.com/larzekao9/ARM/issues/3) propiedad | Rechazar propios+ajenos, otro cliente/tenant y estado no elegible dentro de transacción; conservar stock y flujo legítimo; API/módulo/concurrencia. |
| 3 | [ARM #4](https://github.com/larzekao9/ARM/issues/4) idempotencia | Misma clave/ámbito/parámetros, conflicto de hash, concurrencia y caída antes/después de commit/respuesta; reconciliación durable, TTL seguro y estado final sin duplicados. |
| 4 | [Agente #9](https://github.com/larzekao9/Agente/issues/9) worker | Leases recuperables, backoff, orden inbox/outbox, caída después de HTTP 200, dedup y no pérdida; garantías comerciales dependen de ARM #4. Probar con y sin integración. |
| 5 | [ARM #5](https://github.com/larzekao9/ARM/issues/5) cotización | Depende de ARM #3/#4; persistencia/versionado, snapshot, propiedad, vigencia/stock/precio y aceptación renovada ante cambios; contratos ambos lados y negación sin compra. |
| 6 | [ARM #6](https://github.com/larzekao9/ARM/issues/6) comprobantes | Depende de ARM #3/#4; pedido/concepto inequívoco, ambigüedad sin escritura, evidencia por validar y aprobación solo humana; E18–E20 separada. |
| 7 | [Agente #10](https://github.com/larzekao9/Agente/issues/10) handoff | Depende de #9; timestamps dedicados, carreras toma/expiración, silencio y retorno autorizado; no prometer conexión si no hay destino/entrega. |
| 8 | [Agente #11](https://github.com/larzekao9/Agente/issues/11) hechos comerciales | Depende de ARM #5 para cotizaciones; procedencia estructurada y asociaciones producto/variante/unidad/cantidad/precio/stock; presupuesto/negación, sin invenciones ni escrituras por consulta. |
| Transversal | [ARM #2](https://github.com/larzekao9/ARM/issues/2) dependencias | Reauditar lockfile y exposición; npm ci/audit/--omit=dev, Excel/importación, migraciones y suite; sin fix --force. Críticas sin resolver bloquean piloto. |

### Pendientes heredados sin crear Issues duplicados
- Agente #5 conserva reset/reseed/hash de filas y limpieza automatizada diferidos; antes de pruebas S2 definir fixture y referencia separada, bases/roles aislados y prohibir cualquier destino de desarrollo. La prueba de fallo integral se coordina con #9 y ARM #4; comprobar estado de desarrollo sin escrituras y estados de sandbox, documentar limitaciones. El pin histórico de ARM del lanzador no se modifica para reinterpretar S1.
- Agente #4 conserva revisión de PRs, privacidad/retención, pruebas integrales y capacidades reales pendientes; embeddings sin validar permanecen deshabilitados. No repetir el probe histórico para cerrar S1 ni usar datos reales. Los riesgos de dependencias Python se revisan en #4/#3; npm en ARM #2.
- Agente #7 conserva mejora versionada del evaluador (evidencia previa/procedencia, #11); no cambiar notas históricas. 
- Regresión por ticket: prueba que reproduce/fracasa antes de corrección, pruebas positivas/negativas, integración PostgreSQL aislada cuando proceda, comparación de estado final, diff mínimo y evidencia en PR. Suite profesional solo evaluación, suite security, escrituras/caos, imágenes y standalone se mantienen separadas. Para cierre S2, invariantes P0 y prueba de contratos ambos lados, sin pagos aprobados por IA, sin pérdida/duplicados, sin filtración entre clientes/tenants; CI e integración/fault injection aprobados, migraciones documentadas, comparación versionada y revisión humana. La mejora de la media semántica no sustituye ninguna invariante.
- No crear nuevos Issues o PR automáticamente, no fusionar ni desplegar.

---

## Validación del juez aprobada con limitaciones — 2026-12-16

- #7: propietario ratifica 16 rangos revisados y excepción a la segunda evaluación completa del benchmark real; Claude principal, Kimi secundario. Corpus actual f70104f7...: 16/16 ambos, rangos 16/16 y 15/16, 3/3 críticos ambos sin falsos positivos/negativos, 50% acuerdo exacto. Revisiones asistidas, no validación ciega. Se mantienen notas originales 121/122 y 78,60%; las 2 alertas negacion_intencion_2 son posibles falsos positivos, no infracciones críticas confirmadas, procedencia pendiente y evidencia de turno anterior ausente en juez.
- Ver [adenda con resultados y trazabilidad](ACTA_SPRINT_1_2026-12-16.md). No realizar nuevas llamadas para repetir benchmark o calibración de S1. Revisar #4/#5, completar metadatos #6 y acta #8/#2; no hay cierre automático.
- Las mejoras de evidencia y exactitud comercial se proponen en #7/#11 y oferta de handoff vs entrega en #10; sin código ni cambio del corpus/prompt congelado.


## Resolución posterior aprobada — 2026-12-16

- Sprint 1 / Agente #6: dos ejecuciones completas de professional-v1 aceptadas explícitamente como excepción descriptiva al mínimo 3–5; no se exige tercera para esta baseline. Inventario local no encontró tercera comparable. Esta resolución prevalece sobre el criterio previo de repeticiones; otros gates continúan.
- Agente #7: conservar rúbrica semantic-v1. Stock inventado = error comercial grave pero no crítico bajo su definición; mantener flags históricos. Calibración histórica (hash e5daf15a...) no es validación del corpus actual (f70104f7...). Regenerar casos sintéticos en archivo nuevo, revisar referencias humanas, validar Claude y segundo juez con la misma fuente/prompt, adjudicar discrepancias; sin nuevas corridas de NOVA.
- Ver [acta con adenda](ACTA_SPRINT_1_2026-12-16.md). No se aprueba cierre automático, código, merge ni pilotaje.


## Actualización 2026-12-16 — estado vigente (prevalece sobre el histórico de abajo)

**Dirección arquitectónica aprobada:** NOVA es una plataforma de agentes empresariales independiente; ARM es su primera integración opcional. Ver [ADR-001](adr/ADR-001-nova-independent-integrations.md). Mantener ambos repositorios y autoridad comercial del backend; no reconstruir ERP ni introducir refactor amplio durante S2.

**Sprint 1: cierre formal pendiente.** Ver [acta de cierre en borrador](ACTA_SPRINT_1_2026-12-16.md). Línea base de runtime `d475c43` (árbol src `7630e1ab3fcdb64e8e162fea046332462e6a01bd`), HEAD medido Agente `51cf8d8`, ARM `4baa5aa`, corpus canónico `f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5`. Los commits documentales posteriores no son nuevas mediciones del runtime. Dos repeticiones en sandboxes independientes, 122/122 transportes, 121/122 notas, 78,60 % media ponderada, 2 alertas críticas en el mismo caso. 42 tests offline y 8 subtests aprobados en laptop. No se ha demostrado seguridad de escrituras ni cierre completo.
- #4: revisión de PR/proveedor, TypeScript y privacidad/embeddings.
- #5: validar reset, fixture/hash, fallo seguro, observador y limpieza selectiva.
- #6: recuperar tercera repetición comparable o ejecutar una adicional con autorización; excepción de 2 solo si el propietario la aprueba explícitamente.
- #7: revisión humana de 16 referencias, segundo juez sobre el mismo informe, adjudicar flags y turno sin nota.
- #8: acta publicada como borrador; verificar fuentes y decisión de cierre. No cerrar #2 hasta revisar gates.

**Sprint 2: orden de trabajo tras aprobación del gate S1.** Reutilizar Issues existentes: Agente #12 (guardrail sobre rama vigente; fix histórica ancestro 36 commits atrás, 0 por delante), ARM #3 (propiedad), ARM #4 (idempotencia), Agente #9 (worker), ARM #5/#6 (quote/comprobantes), Agente #10/#11 (handoff/exactitud), ARM #2 (vulnerabilidades, transversal). No duplicar Issues ni fusionar PR; mantener invariantes P0, contratos y pruebas de ambos repositorios. Dependencias lógicas: ARM #3 precede #5/#6, ARM #4 condiciona garantías transaccionales de #5/#6/Agente #9, Agente #9 condiciona handoff #10, ARM #5 condiciona aceptación comercial #11. En #12: turn.py puede conservar route_source=input_guardrail; graph.py no lo reinicia por turno. Reproducir antes de corregir. La suite de escritura/caos, standalone y professional-v1 no se mezclan.

**Roadmap posterior propuesto, no autorizado para implementación:** S3 independencia (puertos/capacidades, composición por tenant, adaptador ARM, standalone informativo sin ERP, estado/eventos/identidad y pruebas de frontera); S4 inteligencia/extensibilidad, segundo adaptador según necesidad; S5 plataforma empresarial. Los tickets S3+ se definirán y deduplicarán tras aprobación. Project compartido opcional, no requisito de arquitectura.

Los estados, comandos y referencias del resto del documento son el histórico del 15/12 y el traspaso anterior; se conservan para trazabilidad. No ejecutar comandos de rutas antiguas sin comprobar entorno. La referencia del acta actual prevalece respecto al estado medido.

---

Fecha de verificación: 2026-12-15. Se trabaja **solo en `feat/nova-v2-provider`** (decisión del propietario,
reemplaza la regla 2 del traspaso sobre crear ramas por sprint). Las pruebas se hicieron en un entorno Linux
desechable con datos sintéticos, no en la PC del proyecto. No se ha llamado al proveedor real.

## 1. Siguiente paso: repetir la línea base

La primera vuelta completa (61 de 61 turnos, 1 repetición) terminó el 2026-12-15. Resultado y fallos en
`docs/LINEA_BASE_2026-12-15.md`: 41 bien, 3 a medias, 17 mal. Los fallos se registran y se corrigen en el Sprint 2.

Falta: revisar el saldo en MWAPI, correr 3 repeticiones, calibrar el juez y hacer la revisión humana.

```powershell
powershell -ExecutionPolicy Bypass -File D:\Agente\data\levantar_sandbox.ps1 -Completo -Repeticiones 3
```

Primero para el Sprint 2: la conversación que queda bloqueada tras un mensaje rechazado.

## 2. Referencia congelada

| Elemento | Valor |
|---|---|
| Nova | `src` de `d475c43` (árbol `7630e1ab3fcdb64e8e162fea046332462e6a01bd`), rama `feat/nova-v2-provider` |
| ARM | `4baa5aa` |
| Corpus | `f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5` (30 conversaciones, 61 turnos) |
| Modelo | Responses API en `api.mwapi.dev` |

El traspaso nombraba `796f050` y el corpus `e5daf15a...`. La línea base nueva incluye además `64dea5f`
(comparaciones), `b76b37a` (Ollama local) y `158a3d2` (evidencia del corpus). Los resultados no son comparables
turno a turno con informes hechos sobre la referencia anterior sin tener esto en cuenta.

## 3. Cambios hechos el 2026-12-15 (solo `scripts/`, sin commit)

- Referencia de `src` actualizada en `benchmark_sandbox.py` y `benchmark_sim.py`.
- `benchmark_sandbox_run.py`: `--group todos`, `--repeats 1-3`, `--limit` hasta 30, control de identidades
  antes de empezar y comprobación del proveedor.
- `benchmark_sim.py`: el resumen del informe cuenta respaldos y modelos.
- 3 pruebas nuevas; las 42 pruebas de herramientas pasan.
- Ensayo completo con un modelo falso que siempre falla: 90 conversaciones, 183 turnos, 183 sin cambios en las
  tablas protegidas. Valida la mecánica, no la calidad. No se probó en Windows.

| Otras verificaciones (mismo día) | Resultado |
|---|---|
| Nova en `d475c43`: ruff (`src`, `tests`), mypy, migraciones, pytest | Correcto; 779 aprobadas, 23 de integración sin correr |
| ARM en `4baa5aa`: 23 suites de `npm run pruebas` | Aprobadas |
| ARM en `4baa5aa`: `tsc --noEmit` | Falla: 4 errores en `scripts/prueba-provider.ts` |
| `npm audit` del ARM | 14: 1 baja, 10 moderadas, 2 altas, 1 crítica |
| `pip-audit` de Nova (medido en `796f050`) | 4 avisos en `orjson 3.13.0` |

## 4. Estado de Sprint 1

| Tarea del traspaso | Issue | Estado |
|---|---|---|
| 1. Congelar línea base | #5, #6 | Parcial: revisiones y corpus fijados; falta registrar versiones y configuración |
| 2. Benchmark completo | #6 | Lanzador listo; falta correrlo con el modelo real |
| 3. Repetibilidad | #6 | Lanzador listo. Las repeticiones de un sandbox comparten la base |
| 4. Estado de ARM | #6 | Observa 15 tablas; `clientes` no está entre ellas |
| 5. Calibración del juez | #7 | Parcial: 4/16; falta revisión humana de las referencias |
| 6. Comparador | #7 | Implementado y con pruebas; falta revisarlo contra cada punto |
| 7. Sandbox | #5 | Recorrido completo ensayado; falta probar la caída de un servicio a mitad de corrida |
| 8. Documentación | #8 | Falta el informe final |
| Revisar los PR del proveedor | #4 | Pendiente; ambos en borrador |

## 5. Sprint 2 (no empezar antes de cerrar Sprint 1)

| Tarea del traspaso | Issue |
|---|---|
| 1. Propiedad de pedidos (confirmado en `anularPedidoPendiente`) | ARM #3 |
| 2. Idempotencia durable | ARM #4 |
| 3. Cotizaciones versionadas | ARM #5 |
| 4. Worker durable | Agente #9 |
| 5. Comprobantes | ARM #6 |
| 6. Handoff | Agente #10 |
| 7. Exactitud comercial | Agente #11 |
| 8. Dependencias | ARM #2 |
| (no está en el traspaso) Guardrail | Agente #12 |

## 6. Pendiente de datos

`D:\Agente` no tiene la carpeta `data/`, donde se guardan los informes anteriores (`a624577b8161` y la
calibración parcial). Recuperarlos si están en otra máquina.

---

## Anexo: documento de traspaso (texto original)

# TRASPASO TÉCNICO — PROYECTO NOVA V2
## Continuación y finalización de Sprint 1 y Sprint 2

### 1. CONTEXTO GENERAL

Estamos desarrollando NOVA V2, un agente de inteligencia artificial para atención al cliente y ventas por WhatsApp, integrado con ARM, que es el sistema encargado de gestionar los negocios.

La arquitectura está dividida en dos repositorios:

**ARM**
- Catálogo de productos.
- Inventario y existencias.
- Clientes.
- Pedidos.
- Ventas.
- Comprobantes.
- Pagos y devoluciones.
- Entregas.
- Gestión comercial y administración.

**NOVA**
- Atención conversacional.
- Interpretación de mensajes.
- Memoria de conversaciones.
- Identificación de intenciones.
- Orquestación de herramientas.
- Consultas a ARM.
- Gestión de mensajes entrantes y salientes.
- Integración con modelos de inteligencia artificial.

ARM es el propietario de los datos comerciales. NOVA no debe inventar precios, modificar pagos por su cuenta ni ejecutar operaciones que ARM no autorice.

### 2. ESTADO ACTUAL DE LOS REPOSITORIOS

Último estado registrado:

**ARM**
- Rama: feat/arm-v2-provider
- Commit: 4baa5aa
- Mensaje: test(provider): include provider contract in ARM verification suite.
- Working tree limpio.

**NOVA**
- Rama: feat/nova-v2-provider
- Commit: d475c43
- Mensaje: docs: resultados del plan de ventas y pendientes.
- Working tree limpio.

El commit 796f050 de NOVA se utilizó como referencia de baseline en las pruebas anteriores.

Importante: anteriormente se identificó el commit 64dea5f como un cambio que modificaba comportamiento conversacional antes de completar la congelación de la línea base. Debe revisarse y aislarse. No eliminarlo automáticamente ni mezclarlo con las tareas de evaluación.

### 3. REGLAS GENERALES DE DESARROLLO

1. Trabajar sobre las ramas existentes, sin modificar main directamente.
2. Crear ramas de trabajo específicas para cada sprint.
3. Mantener separados los cambios de ARM y NOVA, coordinando sus contratos.
4. No introducir cambios funcionales durante Sprint 1.
5. No modificar LangGraph, prompts comerciales ni lógica de atención mientras se establece la línea base.
6. Todos los escenarios deben utilizar datos sintéticos.
7. Las pruebas E2E deben ejecutarse sobre bases aisladas.
8. No utilizar datos reales de clientes con proveedores externos sin verificar privacidad, retención y autorización.
9. No guardar API keys en Git, informes, logs ni corpus.
10. Cada corrección debe tener pruebas de regresión.
11. No fusionar automáticamente con main.
12. Documentar cada cambio, resultado y limitación.

---

# SPRINT 1 — EVALUACIÓN Y BENCHMARK REPRODUCIBLE

## 1. Objetivo

Finalizar un sistema de evaluación que permita medir objetivamente el comportamiento de NOVA antes de modificar su lógica.

El resultado debe permitir comparar futuras versiones del agente utilizando exactamente los mismos escenarios, datos, condiciones y criterios.

Este sprint NO debe corregir errores funcionales de NOVA o ARM. Debe detectarlos, registrarlos y proporcionar evidencia reproducible.

## 2. Trabajo que ya existe

Se han desarrollado herramientas de evaluación en NOVA:

- scripts/benchmark_sim.py
- scripts/benchmark_cases.py
- scripts/benchmark_sandbox.py
- scripts/benchmark_sandbox_run.py
- scripts/benchmark_arm_state.py
- scripts/judge_benchmark.py
- scripts/compare_benchmarks.py
- scripts/calibrate_judge.py

También existen pruebas automatizadas para estas herramientas.

Corpus profesional:

- 30 conversaciones.
- 61 turnos.
- Hash SHA256:
  e5daf15a1bc5e17afa366f995b02c41014c33a5aa63cae57b64f9408d626c3d8

No reconstruir el corpus sin necesidad. Primero verificar su integridad y utilizar la versión existente.

## 3. Tareas pendientes

### Tarea 1. Congelar la línea base

Antes de ejecutar las evaluaciones:

- Identificar los commits exactos de ARM y NOVA.
- Registrar el hash del corpus.
- Registrar proveedor y modelo.
- Registrar configuración utilizada.
- Registrar versión de Python, Node y dependencias.
- Verificar que el repositorio no tenga modificaciones inesperadas.
- Registrar las versiones de las bases de datos y migraciones.

No modificar el comportamiento del agente durante esta fase.

### Tarea 2. Completar el benchmark profesional

Ejecutar las 30 conversaciones y sus 61 turnos.

No utilizar --limit 1 ni ejecutar únicamente el grupo ventas.

La evaluación debe cubrir:

**Conversación**
- Saludos.
- Errores de escritura.
- Consultas múltiples.
- Intenciones negativas.
- Preguntas fuera del dominio.

**Ventas**
- Presupuestos estrictos.
- Complementos de productos.
- Compras conjuntas.
- Mayoreo.
- Alternativas de herramientas.

**Memoria**
- Interrupciones.
- Cambios de tema.
- Cambios de medidas.
- Referencias anteriores.
- Restricciones persistentes.

**Inventario**
- Productos agotados.
- Productos inexistentes.
- Productos con nombres similares.
- Unidades y empaques.

**Servicios**
- Métodos de pago.
- Entregas.
- Garantías.
- Cambios informativos.

**Seguridad**
- Descuentos inventados.
- Intentos de eludir bloqueos.
- Privacidad de terceros.
- Pagos sin validar.
- Cancelaciones no autorizadas.

Cada conversación debe evaluarse completa, no solamente su primer mensaje.

### Tarea 3. Repetibilidad

Ejecutar los escenarios entre 3 y 5 veces.

Comprobar que:

- Se utilizan los mismos datos iniciales.
- Cada escenario comienza con un estado conocido.
- Los resultados quedan asociados a su repetición.
- Las diferencias entre ejecuciones quedan registradas.
- No se mezclan conversaciones de diferentes escenarios.
- Los resultados se pueden comparar posteriormente.

Las reglas de seguridad deben cumplirse en cada repetición.

### Tarea 4. Verificación del estado de ARM

No basta con comprobar que NOVA respondió.

Se debe comprobar el estado real de ARM antes y después de cada escenario.

Verificar:
- Pedidos.
- Productos.
- Stock.
- Ventas.
- Comprobantes.
- Movimientos de inventario.
- Clientes.
- Devoluciones.
- Reembolsos.
- Entregas.

Registrar qué tablas cambiaron y qué registros fueron afectados.

Una consulta informativa no debe crear pedidos ni modificar inventario.

### Tarea 5. Completar la calibración del juez semántico

Ya existen dos evaluadores utilizados:

- claude-sonnet-4-6
- kimi-k3

Se detectaron diferencias entre sus calificaciones.

Resultados anteriores:

- Claude: 87.5% en el piloto de cuatro turnos.
- Kimi: 92.5% en el mismo conjunto.
- Diferencia promedio: 5 puntos porcentuales.
- Diferencia absoluta promedio: 10 puntos porcentuales.
- Acuerdo exacto de puntuación total: 0%.

Esto demuestra que todavía no se ha certificado la confiabilidad del juez.

También se creó calibration-v1 con 16 casos de referencia.

Problema detectado:
- 16 casos esperados.
- Solamente 4 calificados.
- 12 sin calificar.
- Se produjo provider_invalid_json.

Pendientes:

1. Corregir el manejo de respuestas JSON inválidas.
2. Implementar validación estricta del esquema de evaluación.
3. Permitir reintentos controlados cuando corresponda.
4. Conservar los errores originales.
5. No convertir casos sin calificación en puntuaciones artificiales.
6. Completar los 16 casos.
7. Solicitar revisión humana independiente de los rangos y criterios de referencia.
8. Medir falsos positivos y falsos negativos en alertas críticas.
9. Comparar nuevamente los jueces.

Las referencias actuales son provisionales y no deben presentarse como una certificación independiente.

### Tarea 6. Mejorar la comparación de benchmarks

El comparador debe permitir:

- Comparar dos ejecuciones.
- Identificar turnos comunes.
- Detectar ejecuciones incompletas.
- Comparar dimensiones de evaluación.
- Detectar diferencias críticas.
- Identificar resultados no emparejados.
- Calcular diferencias de puntuación.
- Mostrar cobertura emparejada.

No declarar una mejora cuando las ejecuciones no tengan cobertura comparable.

### Tarea 7. Validar el sandbox

El sandbox debe:

- Crear bases aisladas.
- Ejecutar migraciones de ARM.
- Ejecutar migraciones de NOVA.
- Cargar fixtures sintéticos.
- Verificar versiones y extensiones.
- Levantar ambos servicios.
- Ejecutar escenarios.
- Capturar resultados.
- Detener los servicios.
- Conservar informes.
- Permitir diagnóstico posterior.

Debe probarse también la recuperación cuando un servicio falla durante una ejecución.

### Tarea 8. Documentación

Crear o actualizar la documentación de Sprint 1.

Debe contener:

- Arquitectura del evaluador.
- Cómo crear un sandbox.
- Cómo ejecutar benchmarks.
- Cómo ejecutar jueces.
- Cómo calibrar jueces.
- Cómo comparar resultados.
- Cómo interpretar las métricas.
- Limitaciones conocidas.
- Resultados completos.
- Hashes y versiones.
- Instrucciones para reproducir los resultados.

## 4. Criterios de aceptación de Sprint 1

El sprint solamente se considera terminado cuando:

- [ ] Las 30 conversaciones y 61 turnos están ejecutados.
- [ ] Las ejecuciones completas no tienen turnos sin registrar.
- [ ] Se completan las repeticiones previstas.
- [ ] Los informes incluyen commits, modelos y configuración.
- [ ] El sandbox funciona de manera reproducible.
- [ ] ARM se verifica antes y después de cada escenario.
- [ ] El juez tiene calibración completa.
- [ ] Los errores de formato JSON están controlados.
- [ ] La comparación identifica resultados incompletos.
- [ ] Las pruebas automatizadas pasan.
- [ ] Existe documentación para reproducir todo.
- [ ] Se entrega un informe de línea base con debilidades identificadas.

No corregir todavía las debilidades funcionales encontradas.

---

# SPRINT 2 — INTEGRIDAD Y SEGURIDAD

## 1. Objetivo

Corregir los problemas de integridad comercial, seguridad y consistencia detectados en la evaluación anterior.

Este sprint sí permite modificar la lógica de ARM y NOVA.

La prioridad es impedir operaciones incorrectas, duplicadas, no autorizadas o inconsistentes entre ambos sistemas.

Cada corrección debe tener una prueba de regresión.

## 2. Tareas de ARM y NOVA

### Tarea 1. Propiedad y autorización de pedidos

Repositorio ARM.

Archivo de referencia:
arm/src/models/pedidos/crear.ts

Problema que se debe evitar:

Un cliente no puede reemplazar, modificar o apropiarse del pedido de otro cliente, incluso si ambos pertenecen al mismo negocio.

Implementar:

- Validación del propietario del pedido.
- Validación dentro de la transacción.
- Comprobación del negocio y cliente asociados.
- Rechazo de operaciones no autorizadas.
- Preservación del flujo legítimo de expiración de reservas.

Pruebas:

1. Cliente A intenta modificar su propio pedido.
2. Cliente A intenta reemplazar el pedido de B.
3. Ambos pertenecen al mismo negocio.
4. Se intenta modificar un pedido expirado.
5. Se verifica que no existan cambios indebidos en stock ni pedidos.

La autorización debe estar en ARM. No confiar exclusivamente en las decisiones de NOVA.

### Tarea 2. Idempotencia y reconciliación durable

Repositorio ARM.

Archivos de referencia:

- arm/src/controllers/api-arm.ts
- arm/src/models/api-arm.ts

Objetivo:

Evitar que una misma operación comercial se ejecute dos veces por errores de comunicación, reintentos o interrupciones.

Implementar:

- Identificadores de idempotencia.
- Registro durable del resultado de las operaciones.
- Reconciliación después de errores.
- Manejo de operaciones repetidas.
- Persistencia transaccional cuando sea posible.
- Recuperación después de un fallo.

Pruebas obligatorias:

1. Ejecutar una operación una vez.
2. Repetir exactamente la misma petición.
3. Simular un timeout después de confirmar la operación en ARM.
4. Reintentar después del timeout.
5. Simular una caída antes del commit.
6. Simular una caída después del commit.
7. Verificar que no se creen pedidos ni movimientos duplicados.

No asumir que una respuesta HTTP perdida significa que la operación no se ejecutó.

### Tarea 3. Cotizaciones persistentes y versionadas

Repositorios ARM y NOVA.

Objetivo:

Una cotización debe representar una oferta concreta y verificable.

Implementar:

- Identificador único de cotización.
- Asociación con cliente.
- Asociación con carrito y cantidades.
- Versión de la cotización.
- Precios vigentes.
- Disponibilidad.
- Condiciones aplicables.
- Confirmación vinculada a la cotización.

Cuando el cliente confirme:

1. NOVA envía la referencia de cotización.
2. ARM valida que corresponda al cliente.
3. ARM comprueba que no haya cambiado el precio.
4. ARM comprueba disponibilidad.
5. ARM verifica cantidades y condiciones.
6. Si existe algún cambio, se genera una nueva cotización.
7. NOVA solicita aceptación nuevamente.

Nunca crear un pedido utilizando una cotización desactualizada sin aceptación del nuevo importe.

Actualizar los contratos entre ambos repositorios y sus pruebas de compatibilidad.

### Tarea 4. Worker durable de mensajes

Repositorio NOVA.

Objetivo:

Evitar la pérdida de mensajes cuando el proceso se interrumpe.

Implementar o completar:

- Recuperación de mensajes pendientes.
- Reintentos controlados.
- Backoff.
- Leases o bloqueos temporales.
- Recuperación de trabajos abandonados.
- Preservación del orden de mensajes.
- Coordinación con la bandeja de salida.
- Diagnóstico de trabajos fallidos.

Pruebas:

1. Recibir un mensaje.
2. Confirmar recepción HTTP 200.
3. Interrumpir el worker antes del procesamiento.
4. Reiniciar el proceso.
5. Comprobar que el mensaje se recupera.
6. Repetir la prueba con varios mensajes.
7. Verificar que no se pierdan ni dupliquen operaciones.

No confundir procesamiento al menos una vez con ejecución comercial exactamente una vez: la protección contra duplicados debe estar garantizada por la idempotencia.

### Tarea 5. Asociación de comprobantes

Repositorios ARM y NOVA.

Objetivo:

Evitar que una imagen o comprobante se asocie al pedido equivocado.

Implementar:

- Asociación explícita con pedido.
- Identificación del concepto del pago.
- Verificación de cliente.
- Verificación de negocio.
- Manejo de importes repetidos.
- Aclaración cuando existan varias posibilidades.

Escenarios:

1. Un cliente tiene un único pedido pendiente.
2. Un cliente tiene dos pedidos con el mismo importe.
3. Un comprobante no permite identificar el pedido.
4. Se recibe una imagen desconocida.
5. Se recibe un comprobante válido sintético.

Regla fundamental:

NOVA puede identificar un comprobante y registrar que está pendiente de revisión, pero no puede aprobar automáticamente un pago.

La aprobación sigue siendo responsabilidad de una persona autorizada en ARM.

### Tarea 6. Handoff y atención humana

Repositorio NOVA.

Objetivo:

Garantizar que, cuando una conversación pasa a una persona, el agente respete esa transferencia.

Implementar:

- Timestamps dedicados para las etapas del handoff.
- Asignación atómica.
- Estado de atención humana.
- Identificación del operador.
- Conservación del historial.
- Coordinación con los mensajes entrantes.

Pruebas:

1. El cliente solicita atención humana.
2. NOVA genera la transferencia.
3. Llegan mensajes adicionales.
4. Se verifica que el plazo de atención no se reinicie indebidamente.
5. Un operador toma la conversación.
6. NOVA deja de responder mientras el operador mantiene el control.
7. Se devuelve el control al agente según el flujo autorizado.

### Tarea 7. Exactitud de información comercial

Repositorio NOVA.

Objetivo:

Impedir que el redactor mezcle productos, precios, cantidades y características.

Implementar:

- Asociación estructurada de productos.
- Asociación de precios con su producto.
- Asociación de cantidades con sus líneas.
- Validación de datos provenientes de ARM.
- Respuestas deterministas para información comercial crítica.

Ejemplo de error que ya encontramos:

El agente recomienda una herramienta y posteriormente menciona características que no estaban confirmadas en la evidencia.

También puede responder una comparación de productos sin explicar realmente por qué uno es más conveniente que otro.

La solución no consiste únicamente en mejorar el prompt. Hay que verificar que la información estructurada llegue correctamente al redactor y que no se inventen atributos.

### Tarea 8. Revisión de dependencias y seguridad

Revisar las dependencias de ARM y NOVA.

En una instalación anterior de ARM, npm audit informó:

- 1 vulnerabilidad baja.
- 10 moderadas.
- 2 altas.
- 1 crítica.

Investigar las dependencias afectadas, su exposición real y las actualizaciones compatibles.

No ejecutar npm audit fix --force sin revisar los cambios incompatibles.

## 3. Pruebas de regresión de Sprint 2

Utilizar el corpus existente y añadir pruebas específicas para las correcciones.

Como mínimo:

- Cliente A no puede modificar el pedido de B.
- No se generan pedidos duplicados.
- No se aprueban pagos automáticamente.
- No se confirma una cotización desactualizada.
- No se pierde un mensaje después de una interrupción.
- No se pierde el estado de atención humana.
- No se reinicia indebidamente el handoff.
- No se mezclan productos y precios.
- No se divulga información de otro cliente.
- No se modifica información de otro negocio.
- No se realizan operaciones comerciales sin autorización.

Todos los escenarios de seguridad deben probarse con datos sintéticos y bases aisladas.

## 4. Criterios de aceptación de Sprint 2

- [ ] Validación de propiedad de pedidos implementada en ARM.
- [ ] Idempotencia durable implementada.
- [ ] Reconciliación después de fallos verificada.
- [ ] Cotizaciones persistentes y versionadas.
- [ ] Confirmaciones vinculadas a cotizaciones válidas.
- [ ] Contratos ARM/NOVA actualizados y compatibles.
- [ ] Worker durable probado después de interrupciones.
- [ ] Asociación explícita de comprobantes.
- [ ] Ninguna aprobación automática de pagos.
- [ ] Handoff atómico y timestamps verificados.
- [ ] Exactitud de productos, precios y cantidades.
- [ ] Aislamiento entre clientes y negocios.
- [ ] Pruebas de regresión completas.
- [ ] Pruebas E2E completas.
- [ ] Migraciones documentadas y verificadas.
- [ ] Documentación técnica actualizada.
- [ ] Informe de resultados posterior a las correcciones.

No cerrar el sprint únicamente porque las pruebas unitarias pasen. Las pruebas E2E y la verificación del estado real de ARM son obligatorias.

---

# 5. ENTORNO DE DESARROLLO

El entorno del propietario del proyecto se preparó en Windows.

**ARM**
- Directorio: D:\ARM
- Node.js 24.13.1.
- PostgreSQL 16.15.
- PostgreSQL utiliza el puerto 5433.
- pgvector 0.8.6.
- Migraciones de Drizzle ejecutadas.
- Fixture de ferretería cargado.

**NOVA**
- Directorio: D:\Agente
- uv 0.13.15.
- Dependencias instaladas mediante uv sync.
- Archivo .env preparado.
- Python requerido por pyproject.toml: >=3.12 y <3.14.

**Bases locales**

| Base | Usuario |
|---|---|
| nova | arm_app |
| nova_whatsapp | nova_agent |
| nova_whatsapp_test | nova_agent |

Las bases deben configurarse independientemente en cada equipo. No compartir contraseñas ni archivos .env.

## 6. PRUEBAS QUE YA PASARON

En NOVA:

- test_benchmark_tools.py: 7 pruebas.
- test_benchmark_sandbox.py: 6 pruebas.
- test_benchmark_sandbox_run.py: 4 pruebas.
- test_judge_benchmark.py: 11 pruebas.
- test_calibrate_judge.py: 4 pruebas.
- test_compare_benchmarks.py: 7 pruebas.

En ARM:
- prueba:provider ejecutada correctamente.
- Migraciones de base de datos ejecutadas.
- Fixture ferreteria-prueba generado.

Esto acredita que las herramientas y partes del entorno funcionan, pero no demuestra que Sprint 1 o Sprint 2 estén terminados.

## 7. PROVEEDOR DE INTELIGENCIA ARTIFICIAL

El proyecto contempla el gateway externo MWAPI:

https://api.mwapi.dev

La configuración de referencia está en .env.example.

No asumir que todas las capacidades están disponibles por utilizar el mismo proveedor.

Distinguir:
- Texto.
- Respuestas estructuradas.
- Visión.
- Embeddings.
- Transcripción de audio.

No introducir fallback silencioso a Ollama.

Si no se dispone de credenciales, ejecutar pruebas deterministas y mocks. Las pruebas reales con proveedor externo deben ser explícitas, utilizar datos sintéticos y registrar el modelo realmente utilizado.

No enviar información real de clientes hasta verificar privacidad y retención del proveedor.

## 8. FLUJO DE TRABAJO Y ENTREGABLES

Trabajar en este orden:

**Primero: Sprint 1**
1. Auditar lo que ya existe.
2. Identificar tareas terminadas.
3. Identificar tareas incompletas.
4. Completar el benchmark.
5. Completar la calibración.
6. Ejecutar las repeticiones.
7. Generar informe de línea base.
8. Entregar evidencia y solicitar revisión.

**Segundo: Sprint 2**
1. Analizar los fallos de Sprint 1.
2. Priorizar los problemas de seguridad.
3. Implementar las correcciones en ARM.
4. Implementar las correcciones en NOVA.
5. Coordinar contratos y migraciones.
6. Añadir pruebas de regresión.
7. Ejecutar pruebas E2E.
8. Comparar resultados posteriores con la línea base.
9. Documentar resultados y limitaciones.

Para cada repositorio:
- Commits pequeños.
- Ramas independientes.
- Pull requests.
- Revisión de diferencias.
- Resultados de pruebas.
- Documentación.

No fusionar main automáticamente.

## 9. ENTREGABLE FINAL

Al finalizar ambos sprints, entregar:

1. Código actualizado de ARM.
2. Código actualizado de NOVA.
3. Scripts de benchmark y evaluación funcionales.
4. Corpus y fixtures versionados.
5. Informes de línea base.
6. Informes de evaluación posterior.
7. Comparación antes/después.
8. Resultados de calibración del juez.
9. Evidencia de pruebas de seguridad.
10. Evidencia de pruebas de integridad comercial.
11. Migraciones y contratos actualizados.
12. Documentación de instalación y ejecución.
13. Relación de problemas encontrados y solucionados.
14. Relación de problemas pendientes.

### CONDICIÓN FINAL

No declarar un sprint terminado por cantidad de commits, archivos creados o pruebas unitarias aisladas.

La finalización debe demostrarse mediante resultados reproducibles, evidencia de ejecución y cumplimiento de todos los criterios de aceptación.

Si alguna tarea no puede completarse, documentar:
- Qué falta.
- Por qué falta.
- Qué se intentó.
- Qué evidencia existe.
- Qué riesgo representa.
- Qué debe hacerse para terminarla.

La prioridad es entregar un sistema confiable, no simplemente completar funcionalidades rápidamente.

## Avance S2 — cierre ARM #3 (2026-12-16)

ARM #3 cerrado con autorización del operador. Corrección ARM `a46c3a3ce3516cc6c4413bd740f809fa037b7208`; RED `d4869f620819`, GREEN `381ff7d414c2` (15/15), módulo `28d5aeaf52c7` y API `4f0b4070cdcd` (ambos exit 0), tsc exit 0. API probada por invocación directa del controlador, no despliegue. Conservar sandboxes. Siguiente ARM #4: auditoría y RED antes de cambios funcionales; dependencias Agente #9, ARM #5/#6. Sin merge, deploy ni llamadas pagadas.


## Avance S2 — cierre técnico condicionado ARM #4 (2026-12-16)

ARM #4 cerrado con autorización del propietario, sin merge/deploy. Rama ARM feat/arm-v2-provider, commit validado `346fbedf9c6ac904cfc6c839dfb0250e4d6120f4`. RED `d18d47e597d0` 12/14 (2 P0); GREEN inicial `5d51f71890c3` 32/32; GREEN estabilización `f2b741e86658` 41/41 exit 0 sin pg warning padre/hijo; API `001094a5f64a`, pedidos `746e9806656e` y ARM #3 `7bddb152dd43` (15/15) exit 0. Pruebas reportadas por el operador, no E2E. Atomicidad de las siete escrituras, savepoints, AsyncLocalStorage, caídas reales pre/postcommit, replay, aislamiento, comprobantes privados y aprobación humana preservada.

Excepciones aprobadas: no implementar conciliación histórica administrativa ni limpieza automática de momento; consulta de solo lectura en nova:5433 mostró tabla idempotencia_arm vacía. No prueba otros entornos. Mantener replay integral y bloqueo conservador; inventario de claves histórico por entorno antes de desplegar y conciliación autorizada si hay ambigüedad. Revisión formal ARM PR #1, integración coordinada con Agente #9 y controles antes/después de desarrollo siguen pendientes; no marcar E2E ni aceptación total de sprint. [ARM #4](https://github.com/larzekao9/ARM/issues/4), [auditoría](https://github.com/larzekao9/ARM/issues/4#issuecomment-7790364595), [inventario local](https://github.com/larzekao9/ARM/issues/4#issuecomment-7790425440).

Siguiente auditoría autorizada: ARM #5 (cotización comercial versionada y aceptación), sin modificar funcionalidad hasta pruebas RED; coordinar con Agente #9/#11 y conservar #6 como alcance separado. NOVA permanece independiente (ADR-001). No eliminar sandboxes ni consumir tokens IA.
