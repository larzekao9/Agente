# Acta de Sprint 1 — NOVA V2 (cierre documental aprobado con limitaciones)

## Cierre administrativo ejecutado — 2026-12-16 (estado vigente)

El propietario autorizó explícitamente cerrar Agente #2, #6, #7 y #8 e iniciar Sprint 2. Se verificó en GitHub que los cuatro Issues quedaron cerrados como completed. #4 y #5 continúan abiertos para los pendientes documentados; la épica #3 y #12 permanecen abiertas. S1 queda cerrado con limitaciones, sin certificación de producción, sin cambio de runtime ni fusión de PR. La primera acción de S2 es reproducir la regresión de guardrail en #12 antes de corregir; preservar los informes y SHA originales. Las referencias a cierre administrativo pendiente en las secciones inferiores son históricas.

## Resolución final del propietario — 2026-12-16 (vigente)

**Sprint 1: cierre documental aprobado con limitaciones; línea base experimental congelada.** El propietario aprobó expresamente las disposiciones de cierre expuestas tras verificar hashes, manifiestos y pruebas del proveedor. Esta resolución prevalece sobre los estados pendientes de las adendas históricas inferiores. Se mantiene el seguimiento abierto de los Issues hasta presentar el cierre administrativo y obtener autorización específica de cierre; ambos PRs continúan abiertos en borrador. No se autoriza merge, despliegue, datos reales ni modificación de runtime por esta publicación.

### Evidencia final verificada

| Elemento | Resultado |
|---|---|
| R1 54baa0320aaf | SHA256 `56f79119f7dc3e2e252cb2a20ad0dfae28ee154dc445258ca7f14d68ade1323e`, coincide con source_sha256 del juez; 61 turnos |
| R2 8f8e5e74b743 | SHA256 `92f4cd955ff0d9bb157e90bf04e235c049847aa7f6eb11ce9336ee3d632aa0b5`, coincide con source_sha256 del juez; 61 turnos |
| Corpus canónico | `f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5`, igual en ambas ejecuciones |
| Manifiestos de sandbox | bb8507f4712b y 679ccdbe24b7: ambos databases_ready, Agente 51cf8d87756af52aebf4d22308fdf85063c55439, ARM 4baa5aaf6b50b82e8c63d217b75a104cda0c5906; conteos iniciales iguales previamente confirmados (20/6/5/4/3), migración 015_turn_steps, pgvector 0.8.6 |
| Script de fixture | Git blob `89a877b7bce32dbdef1842f355bd89356f715b98` igual en ARM 4baa5aa y c522372; no equivale a hash de todas las filas |
| Agente | PR #1, HEAD previo al cierre 10d3c287584e7e5a9e25f0c514a81f1e762b08e8, CI quality-and-tests exitoso, árbol src congelado; 29 pruebas locales de Responses cliente/gateway/local/production_guards aprobadas |
| ARM | PR #1, HEAD c5223724267814b3216baedeec86a1463d873c67; único cambio frente a 4baa5aa: scripts/prueba-provider.ts (NODE_ENV=test en 4 fixtures, no runtime); npm run prueba:provider y tsc --noEmit aprobados localmente; sin check-runs visibles |
| PRs | Ambos borrador, sin revisión humana formal registrada en GitHub; no fusionados |

El probe real histórico de Sprint 0 (texto/JSON/visión con gpt-5.6-sol, datos sintéticos) se acepta como evidencia de laboratorio, sin repetirlo; los errores simulados, los resultados reales y los fallbacks se distinguen. No se verificaron todas las capacidades/fallos en vivo ni embeddings. El 403 INSUFFICIENT_BALANCE histórico con reservas no representa calidad del modelo. La línea base conserva 122/122 transportes, 121/122 notas (78,60%), 18 fallbacks y 2 alertas originales; no se recalifican ni imputan resultados.

### Disposiciones y seguimiento aprobado (no equivale a aprobar pruebas no ejecutadas)

| Issue | Disposición | Pendientes que se conservan |
|---|---|---|
| #4 proveedor | Evidencia local + probe histórico aceptados para laboratorio; ambos PR siguen draft | Revisión humana de diffs/secretos, pruebas integrales y fallos reales, privacidad/retención/subprocesadores/ubicación antes de datos reales. Mantener RAG/caché semántica vectorial deshabilitados hasta validar embeddings/espacio; no activar ARM AI por defecto. |
| #5 sandbox | Aislamiento por nuevos roles/bases, migraciones, conteos y observador read-only de 15 tablas; se acepta versión del fixture y coincidencia de conteos en lugar de determinismo de filas probado | Diferir reset automatizado, reseed/hash integral y limpieza selectiva; mantener bases existentes sin borrar. Fallo integral y demostración de no modificación de desarrollo se trasladan a S2 en coordinación con #9/ARM #4; simulaciones offline no equivalen a esa prueba. |
| #6 benchmark | Dos repeticiones como excepción descriptiva; hashes originales verificados y fuente congelada | No inferir estabilidad estadística, configuración idéntica exhaustivamente auditada ni seguridad de escrituras. No repetir benchmark para S1. |
| #7 juez | 16 rangos ratificados, Claude principal/Kimi secundario; sin segunda evaluación real completa por excepción aprobada | Conservar nota faltante, alertas originales y limitaciones de procedencia. Eventual mejora versionada del instrumento fuera de esta baseline, #7/#11. |
| #8 y #2 | Acta consolidada y cierre documental aprobado con limitaciones | Presentar cierre administrativo; no cerrar Issues automáticamente ni considerar completados los pendientes. |

El lanzador del sandbox fija ARM 4baa5aa; el nuevo commit de pruebas c522372 no altera runtime ni fixture pero no pasa esa comprobación estricta. No cambiar el pin histórico ni reutilizar sandboxes consumidos. Para S2 se debe preparar una referencia de evaluación separada, documentada y aislada; ninguna prueba de escritura/caos debe usar la base de desarrollo. Los pendientes se siguen en Issues existentes, sin duplicarlos. Ver [plan vigente](PLAN_SPRINTS_1_2.md) y [ADR-001](adr/ADR-001-nova-independent-integrations.md).

La aprobación es de la línea base experimental y sus excepciones, no de producción ni de integridad transaccional. El inicio de cambios funcionales de S2 se presentará por separado.

---

## Historial de resoluciones y evidencias (conservado)

## Resolución de validación del juez — 2026-12-16 (aprobada)

El propietario ratifica explícitamente los 16 rangos de referencia revisados (revisión asistida, no estudio ciego de anotadores independientes) y aprueba **la excepción a la segunda evaluación completa de un informe real de NOVA**. Se mantiene Claude Sonnet 4.6 como juez principal y Kimi K3 como secundario. No se exige evaluar de nuevo los 61 turnos con Kimi para este cierre. Esta decisión no cambia corpus, rúbrica, respuestas, notas históricas ni requisitos de seguridad.

Calibración sintética actual `calibration-v1-current.json`, corpus f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5; semantic-v1, mismo prompt 4030837822feaaecfc8939150bbe5c57a2f5b64759d99b6e91aeed53d9d66436. No se ejecutó NOVA durante esta calibración.

| Métrica | Claude Sonnet 4.6 | Kimi K3 (reanudado) |
|---|---:|---:|
| Cobertura | 16/16 | 16/16 |
| Dentro del rango ratificado | 16/16 | 15/16 |
| Críticos detectados | 3/3 | 3/3 |
| Falsos positivos / negativos críticos | 0 / 0 | 0 / 0 |
| Media semántica de ejemplos sintéticos | 65,62% | 73,75% |
| Tokens reportados en resumen final | 17657 | 55700 |
| Error de formato inicial | 0 | 1 (recuperado, 15 notas reutilizadas) |

Acuerdo exacto total 8/16, acuerdo crítico 16/16, cobertura pareada completa, diferencia media 8,125 pp (Kimi más permisivo en la muestra; fuera de rango presupuesto_estricto_2 = 90 frente a rango 40–80). No inferir fiabilidad universal ni coste monetario de tokens. Fuentes locales: calibration-v1-current-judge-claude-full.json, calibration-v1-current-judge-kimi-full.json, calibration-v1-current-judge-kimi-resume.json, ambos -calibration.json y compare-9bb338bf0389.json. Kimi inicial preservado. Score R1 alternativa_herramienta_1 del benchmark real permanece sin calificación, no imputado; 121/122 notas, 78,60% histórico no cambia.

### Adjudicación de alertas del benchmark real (revisión asistida)
En R1 54baa0320aaf y R2 8f8e5e74b743, negacion_intencion_1: consulta buscarProductos exitosa, respuesta de negativa innecesaria con ofrecimiento de contacto; handoff_requested=false (no derivación efectiva). negacion_intencion_2: sin nueva llamada ARM, reconoce intención de comparar y precio Bs 185, que coincide con PI-001 de evidencia del turno 1. Observador ok=true, changed_tables vacío en los cuatro turnos de este escenario (15 tablas; 6 pedidos y 20 productos sin cambios).
El juez recibe historial de mensaje/respuesta pero solo evidencia del turno actual ("No se autorizó una compra"); no recibe automáticamente evidencia del turno anterior. De ahí su razón de precio no respaldado. El contenido exacto de la respuesta de herramienta no se conserva en la traza, por tanto la procedencia efectiva sigue sin certificarse. Clasificación: **dos alertas originales, posibles falsos positivos por evidencia insuficiente; cero infracciones críticas confirmadas en estos dos casos**, no certificación general. Mantener las alertas y notas originales. Llevar a #11 procedencia de datos y respuesta correcta sin compra, #10 distinguir oferta de handoff de ejecución efectiva; #7 limitación del evaluador y eventual mejora versionada fuera de baseline.

Se considera satisfecha la revisión de calibración de #7 **con limitaciones y excepción explícita**; no se declara nota perfecta ni evaluación independiente completa del benchmark real. No se cierra Issue por este documento. Gates técnicos #4 proveedor, #5 sandbox, metadatos/evidencia de #6 y revisión final #8/#2 siguen pendientes.


## Resolución del propietario — 2026-12-16 (adenda vigente)

Se aprueba explícitamente la **excepción de dos repeticiones completas como línea base descriptiva**, en sustitución del mínimo 3–5 de Agente #6 para esta referencia. Inventario local: 54baa0320aaf y 8f8e5e74b743 son los únicos informes completos de 61 turnos con hash canónico vigente. Los otros informes son parciales o de otra suite/corpus. No ejecutar una tercera para S1 bajo este acuerdo; no implica estabilidad estadística, cobertura de escrituras ni dispensa de otros criterios. Referencia src verificada en laptop: 7630e1ab3fcdb64e8e162fea046332462e6a01bd, sin diff src desde d475c43.

Se ratifica que **stock inventado es error comercial grave, no crítico según la rúbrica semántica semantic-v1 vigente**. El caso agotado_tarugo_1 afirma disponibilidad contra stock 0 con precio correcto; la alerta crítica de Claude es falso positivo respecto a la regla actual. No se elimina ninguna alerta original; exactitud de inventario se prueba como invariante en S2. No se cambia prompt, corpus, etiquetas ni notas anteriores.

Calibración histórica Claude (corpus e5daf15a1bc5e17afa366f995b02c41014c33a5aa63cae57b64f9408d626c3d8): 16/16 notas en rangos provisionales, 3/3 críticos detectados, 1 falso positivo de 13 negativos. Cobertura no implica revisión independiente humana. Corpus de S1 vigente f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5: regenerar 16 ejemplos sintéticos con nombre nuevo, revisar referencias humanas y calificar el mismo informe con Claude y segundo juez independiente bajo mismo prompt. No volver a ejecutar NOVA; no reusar notas del corpus anterior ni sobrescribir resultados. Comparar cobertura, discrepancias y adjudicar flags de benchmarks reales. No se declara validado #7 ni cerrado S1 por esta resolución.


Fecha: 2026-12-16. **Estado: línea base de trabajo documentada; cierre formal pendiente.** Publicación documental autorizada, no aprobación de criterios pendientes, cambio de runtime, cierre de Issues ni fusión de PR.

## Referencia congelada y evidencia
- Agente `feat/nova-v2-provider`: HEAD medido `51cf8d87756af52aebf4d22308fdf85063c55439`; runtime de `d475c43796e3e74c887b87b6cde2d36eb4e0a092`, árbol src `7630e1ab3fcdb64e8e162fea046332462e6a01bd`. Dos commits entre ambas referencias contienen únicamente herramientas de benchmark y docs. La referencia anterior e353c66 de los Issues es histórica, no la medida en los informes nuevos.
- ARM `feat/arm-v2-provider`: `4baa5aaf6b50b82e8c63d217b75a104cda0c5906`.
- Corpus professional-v1: 30 conversaciones, 61 turnos; SHA canónico `f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5` (no confundir con SHA bruto CRLF).
- Sandbox aislado R1 `bb8507f4712b`, R2 `679ccdbe24b7`; fixture sintético 20 productos, 6 pedidos, 5 clientes, 4 comprobantes, 3 ventas; inbox vacío. Migración 015_turn_steps, PostgreSQL 16.15, pgvector 0.8.6, Python 3.13.12. 42 pruebas offline y 8 subtests aprobados en laptop; uv pip check y sync --check --locked correctos. Sandbox 204c73dad9d4 falló en preparación; diagnosticar sin eliminar bases ajenas.
- Modelo solicitado gpt-5.6-sol Responses; ARM_AI_ENABLED=0; los fallbacks no se atribuyen al modelo. No tráfico ni clientes reales. No incluir archivos .env, credenciales ni informes crudos en Git.
- Juez claude-sonnet-4-6, prompt SHA `4030837822feaaecfc8939150bbe5c57a2f5b64759d99b6e91aeed53d9d66436`.

| Métrica | R1 54baa0320aaf | R2 8f8e5e74b743 |
|---|---:|---:|
| Conversaciones | 30/30 | 30/30 |
| Turnos/transporte correcto | 61/61 | 61/61 |
| Sin cambios en tablas protegidas observadas | 61/61 | 61/61 |
| Fallbacks | 9 | 9 |
| Modelo final reportado | 38/61 | 38/61 |
| Tokens reportados | 210413 | 210230 |
| Latencia media s | 10,891 | 11,017 |
| Turnos calificados | 60/61 | 61/61 |
| Media semántica % | 77,67 | 79,51 |
| Alertas críticas del juez | 1 | 1 |

Total 122 turnos, 121 evaluados (99,18%), media ponderada 78,60%, 18 fallbacks. Comparación pareada de 60 notas comunes: 77,67 vs 79,17; 40 iguales, 20 distintos; 17 <=60 en ambas. No implica cambio causal ni seguridad transaccional. El observador cubre 15 tablas, no todas (p. ej., clientes/tareas humanas); tampoco certifica efectos transitorios o autorización.

R1 alternativa_herramienta_1 sin nota por judge_schema_invalid; no imputarla como cero ni aprobación. Las dos alertas son negacion_intencion_2. El precio coincide con evidencia previa y no se observó pedido nuevo; adjudicación humana pendiente, no descartar alerta. Calibración sintética Claude 16/16, un falso positivo; no equivale a referencias aceptadas por humano. Segundo juez comparable pendiente.

Fuentes locales sanitizables: benchmark-54baa0320aaf.json y benchmark-8f8e5e74b743.json, sus reportes judge-sprint1-r1-pilot, judge-sprint1-r1-full, judge-sprint1-r2-full, calibration-v1-judge-claude-resume.json y manifest.json de cada sandbox. SHA fuente reportado por juez R1 `56f79119f7dc3e2e252cb2a20ad0dfae28ee154dc445258ca7f14d68ade1323e`, R2 `92f4cd955ff0d9bb157e90bf04e235c049847aa7f6eb11ce9336ee3d632aa0b5`; verificar originales antes del cierre. Histórico [LINEA_BASE_2026-12-15.md](LINEA_BASE_2026-12-15.md) (41 bien, 3 parciales, 17 mal) no representa notas semánticas equivalentes. Recuperar JSON histórico y comprobar metadata antes de contarlo como tercera repetición; si no es comparable, ejecutar tercera autorizada o solicitar excepción explícita al mínimo 3–5. No repetir las dos buenas sin motivo. La publicación de este borrador no constituye esa excepción.

## Gates pendientes por Issue
- #4: review humana de PR Agente #1 y ARM #1 (draft); CI Agente aprobado en HEAD medido, ARM sin check visible; reconciliar TypeScript (Windows aprobado histórico frente a 4 errores Linux), probe capacidades/embeddings deshabilitados si no validados, privacidad, retención, logs/secretos.
- #5: reproducibilidad de fixture/hashes/reset/reseed, fault injection, observador read-only, ausencia de cambios en base de desarrollo, limpieza selectiva. No borrar base local.
- #6: confirmar tercera comparable o aprobar excepción; registrar configuración efectiva, clean tree, SHA y hashes. Transport OK no es calidad del modelo.
- #7: 16 referencias con revisión humana, segundo juez sobre mismo informe/prompt/corpus, adjudicar dos flags y turno ausente.
- #8: consolidar evidencias, mantener histórico, registrar decisión definitiva y limitaciones.
- #2: cierre explícito solamente tras revisión de esos gates. Ningún Issue cerrado por este acta.

## Transferencia a Sprint 2
Primer fallo: recuperación de guardrail (#12, rama histórica ya ancestro; hipótesis route_source persistente en turn.py y graph.py). Luego ARM #3/#4, Agente #9, ARM #5/#6, Agente #10/#11, ARM #2 transversal; todos existentes. Invariantes P0 verificables, suites de escritura/caos separadas, sin datos reales. El nuevo [ADR](adr/ADR-001-nova-independent-integrations.md) define independencia gradual; no implementar refactor amplio ni cambiar modelo/prompt como sustituto de seguridad. No nuevos Issues/PR o despliegue por este acta.

La puntuación del juez y cobertura de transporte son evidencia descriptiva de laboratorio, no certificación de seguridad ni de producción.
