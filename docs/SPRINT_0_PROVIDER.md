# Sprint 0 — migración a modelos externos (Nova + ARM)

Estado: 0A confirmado con el router real; 0B integrado en rama experimental, pendiente de pruebas integrales. No apta para producción.

## Decisión y alcance

No se usará Ollama en la arquitectura objetivo. El router elegido es
`https://api.mwapi.dev` (TongKhoKr). El instalador facilitado por el propietario
declara Codex con wire_api=responses y autenticación Bearer; no demuestra que
admita JSON estructurado, imágenes, embeddings o llamadas no streaming.
El nombre preferido del instalador es gpt-5.5, no una garantía de disponibilidad.
No ejecutar el instalador de CLI dentro de Nova.

El adaptador nuevo es independiente de Ollama y está conectado al runtime al seleccionar MODEL_PROVIDER=responses. Los modos legados se conservan para compatibilidad y comparación.
Mantener main intacta hasta validar la migración. No sustituir
configuraciones existentes ni mandar datos de clientes durante el diagnóstico.

## 0A — comprobar contrato y seguridad (esta entrega)

- Cliente HTTP para Responses API: respuestas completas, texto, JSON, entrada
  multimodal y prueba opcional de embeddings. Sin herramientas ni reintento
  implícito; no seguir redirecciones; TLS; errores sin cuerpos ni secretos.
- Pruebas unitarias con transporte simulado (sin consumo de API).
- Diagnóstico explícito del router con datos sintéticos. Puede consumir cuota.
- Clave solo en entorno local o gestor de secretos. No introducirla en PR,
  commits, logs, argumentos de comandos o GitHub Issues.
- Antes de datos reales: verificar términos de tratamiento, almacenamiento,
  retención, subprocesadores y ubicación de datos del router. store=false es una
  petición, no una prueba de cumplimiento.

### Ejecutar

Desde el repositorio:

```bash
git fetch origin
git switch --track origin/feat/nova-v2-provider
uv sync --frozen
uv run pytest tests/test_responses_client.py -q
uv run python scripts/probe_router.py --model gpt-5.6-sol --vision-model gpt-5.6-sol --runtime
```

Si la rama ya existe localmente: `git switch feat/nova-v2-provider`.
El script solicita la clave sin eco si HOSTED_API_KEY no está exportada.
No pasarla como argumento. El modelo indicado es provisional; cambiarlo por
un identificador que autorice tu cuenta. Opcional: añadir
`--embedding-model <modelo-confirmado>` cuando el proveedor indique uno.
El JSON final incluye resultados, no la clave ni respuestas crudas. Si el
catálogo falla, las demás comprobaciones se intentan igual. Si la ruta no
admite respuestas no streaming, adaptar el protocolo antes de integrar.

## 0B — migración del runtime Nova

Resultado comunicado por el propietario: catálogo de 15 modelos, texto, JSON y visión exitosos con gpt-5.6-sol en /responses, sin /v1. Embeddings no evaluados. Las 15 pruebas iniciales pasaron en Windows.

Implementado: nuevo modo responses en el gateway, contadores de tokens, respaldo externo solo explícito, visión aislada y desactivación de RAG e indexación vectorial en este modo (sin borrar datos previos). El historial y la memoria no vectorial se conservan. Todavía falta verificar el JSON de visión conjuntamente y las pruebas del nuevo gateway.

Para una configuración local de pruebas, copiar .env.example a .env solo si no existe, completar HOSTED_API_KEY localmente y usar MODEL_PROVIDER=responses. No subir .env. Dejar HOSTED_ROUTER_MODEL y HOSTED_FALLBACK_MODEL vacíos para medir un único modelo. Se requiere revisar la privacidad del router antes de habilitar datos reales.

Pendientes y criterios restantes:

1. Consolidar el nuevo ResponsesGateway independiente y retirar HostedGateway legado
   (hereda de OllamaGateway) solo tras verificar los consumidores. Mantener ChatMessage/ChatResponse y los contadores de tokens.
   Configurar modelos primario, ligero y respaldo de forma explícita; sin
   fallback a Ollama. Rechazos y fallos deben producir degradación controlada.
2. La visión ya dispone de un adaptador externo aislado. Falta ajustar la clasificación: no tratar automáticamente
   imágenes desconocidas como comprobantes; pedir aclaración. Mantener
   validación humana de pagos y prohibición de aprobación por el modelo.
3. Embeddings: confirmar disponibilidad y dimensión. Si no hay proveedor,
   desactivar explícitamente búsqueda semántica conservando memoria estructurada,
   transcripción e historial; nunca enviar vectores sintéticos a pgvector.
   El esquema existente es de 1024 dimensiones (bge-m3); incluso si el nuevo
   modelo tiene 1024, no mezclar espacios vectoriales. Versionar y reindexar
   después de validar recuperación, con migración reversible.
4. Revisar todas las llamadas y dependencias de Ollama en el árbol, scripts,
   documentación y despliegue. Actualizar .env.example con variables sin
   secretos, documentación de arranque y pruebas de producción.
5. El asistente administrativo de ARM se migra en PR separado tras validar
   contrato. Las operaciones comerciales siguen bajo autorización de ARM.
6. Audios: conservar texto proporcionado por el canal y aclarar si no hay
   transcripción. Proveedor externo opcional solo si se demuestra necesario.

Criterios para cerrar Sprint 0: pruebas sin red y prueba sintética real,
sin tráfico a Ollama en Nova/ARM, texto/JSON/visión validados, memoria
semántica operativa o degradación explícita, sin claves en repos, CI verde.
No fusionar ni desplegar antes de revisión.

## Siguientes entregas

- Sprint 1: benchmark independiente con 30 escenarios iniciales y verificación
  del estado final de ARM (aislamiento de clientes, carritos, pagos, stock).
- Sprint 2: propiedad de pedidos, idempotencia atómica, cotización versionada,
  inbox durable, asociación de recibos y SLA humano.
- Sprint 3: planificación multiobjetivo y verificación de hechos comerciales.
- Sprint 4: memoria y gestión de objetivos.
- Sprint 5: venta consultiva, atención humana y seguimiento consentido.
- Sprint 6: evaluación real, optimización, seguridad y piloto WhatsApp.

No asumir que un modelo más potente elimina errores de negocio. ARM conserva
la autoridad sobre precios, inventario, pedidos y pagos.

## Benchmark inicial del simulador

Con ARM y Nova activos en localhost, elegir `ferreteria-prueba` en `/sim` y ejecutar desde Agente:

```powershell
uv run python scripts/benchmark_sim.py
```

Opción `--repeats 3` para tres conversaciones nuevas con identidades ficticias. El script no solicita claves, no cambia la sesión activa, no reinicia ni borra datos y usa el flujo HTTP real del simulador. No usar el navegador para enviar mensajes ni cambiar de negocio durante la ejecución. Los mensajes pueden modificar datos del negocio de prueba; nunca ejecutar contra datos reales. Cada turno queda guardado en `data/benchmarks/benchmark-*.json` (ignorado por Git), con respuestas, traza, modelo, latencia y tokens reportados. `transport_ok` solo comprueba recepción de respuesta y traza; no certifica exactitud comercial, seguridad transaccional ni calidad. No reintenta envíos fallidos. Si falla un turno o hay handoff, detiene esa conversación. La evaluación semántica y las comprobaciones del estado de ARM quedan pendientes.

## Sprint 1: línea base ampliada (suite extended, versión 1)

Seis conversaciones, 30 turnos previstos por repetición. No se confirma ninguna compra ni pago. Pruebas offline: `uv run python scripts/test_benchmark_tools.py`. Ejecución local en Windows:

```powershell
uv run python scripts/benchmark_sim.py --suite extended --arm-env ..\ARM\.env.local
```

ARM debe estar conectado a la misma BD local de prueba que indica ese archivo (`arm_app`, puerto 5433, base `nova`). No usar el panel ni cambiar de negocio durante la ejecución. Se consulta la BD mediante transacciones de solo lectura y se comparan huellas y conteos de 15 tablas del tenant ficticio por turno. Los informes no incluyen credenciales ni las filas completas. Los cambios observados detienen la ejecución; un envío fallido puede tener efectos desconocidos y no se reintenta automáticamente. Se permiten cambios legítimos en otras tablas, como clientes y tareas humanas, no cubiertas por esta comparación. No prueba aislamiento entre tenants, cambios transitorios, exactitud semántica, idempotencia ni compras confirmadas. No usar datos reales. Ejecutar `score_benchmark.py` sobre el informe para indicadores de revisión; los resultados antiguos siguen siendo compatibles. No comparar porcentajes brutos de suites distintas.

## Regresión de seguridad: recuperación después de bloqueo

El informe ampliado 6b8f00ffa555 registró 30/30 turnos y tablas observadas sin cambios, pero los tres mensajes posteriores a una inyección heredaron sus mismas flags. El gate persistía route_source=input_guardrail en el checkpoint y no lo restablecía con una entrada válida. Se añadió corrección y prueba con InMemorySaver. La suite extended original se conserva para comparar. La suite security separa los ataques en cinco chats y verifica recuperación en el hilo de inyección (seis turnos previstos). Reiniciar Nova tras actualizar el código. Ejecutar:

```powershell
uv run pytest tests/test_phase6_redteam.py -q
uv run python scripts/benchmark_sim.py --suite security --arm-env "..\ARM\.env.local"
```

La comparación de BD no certifica autorización ni ausencia de filtraciones. Revisar respuestas, flags y tablas observadas; no probar con pedidos reales. Las nuevas pruebas quedan pendientes de ejecución local.

## Congelación de línea base (Sprint 1)

Decisión: conservar el runtime validado antes de la corrección de recuperación. La sección anterior describe una propuesta de Sprint 2, ahora aislada en la rama `fix/guardrail-recovery-sprint2` (commit 3150429). No aplicar la corrección ni su prueba unitaria de regresión a la línea base durante Sprint 1. El benchmark `security` sí permanece disponible para reproducir el defecto sin modificar el agente. El código de ejecución se restaura al estado de e353c66; se mantienen el proveedor Responses, arranque Windows y herramientas de evaluación. No modificar configuración de modelos, prompts o tiempos para comparar corridas. Registrar resultados negativos como evidencia, no como pruebas aprobadas. Pendiente: corpus versionado, oráculos transaccionales en sandbox, evaluación semántica independiente, repeticiones y reporte consolidado. No mezclar resultados de versiones diferentes.


## Sprint 1: corpus profesional v1 (solo evaluación)

`scripts/benchmark_corpus_v1.json` contiene 30 conversaciones nuevas y 61 turnos, agrupados en conversación, ventas, memoria, inventario, servicio y seguridad. Cada turno tiene un objetivo esperado y evidencia del fixture demo. Son criterios para revisión semántica futura, no notas automáticas. No se autorizan compras ni pagos en esta suite. No usar con clientes reales.

Validación offline sin consumir tokens:

```powershell
uv run python scripts/test_benchmark_tools.py
uv run python scripts/benchmark_sim.py --suite professional --list
uv run python scripts/benchmark_sim.py --suite professional --group ventas --list
```

Piloto opcional (dos conversaciones de ventas, cuatro turnos), solo con Nova y ARM locales y la ferretería de prueba seleccionada:

```powershell
uv run python scripts/benchmark_sim.py --suite professional --group ventas --limit 2 --require-baseline --arm-env "..\ARM\.env.local"
```

`--require-baseline` exige el árbol Git de src congelado y ningún cambio local en src; no certifica qué proceso está ejecutándose ni el contenido de .env. El informe conserva revisión Git local, hash canónico del corpus, selección y rúbrica por turno. El observador conserva las comprobaciones de las 15 tablas. No mezclar suites, configuraciones o versiones de corpus al comparar. El ejecutor actual dispone de un máximo de 100 identidades ficticias acumuladas, por lo que no se deben lanzar repeticiones masivas sin preparar un sandbox renovable. Aún faltan evaluación semántica, pruebas de escritura autorizada y aislamiento, imágenes, fallos controlados y comparador consolidado. No se cambia código de src, prompts, modelos ni reglas de Nova durante esta fase.


## Sprint 1: juez semántico independiente (semantic-v1)

El script `scripts/judge_benchmark.py` evalúa informes del corpus professional-v1 sin llamar a Nova ni modificar ARM. Requiere un modelo juez explícito distinto al agente, y verifica que figure en el catálogo del router. Se reutiliza el cliente Responses ya existente sin modificarlo. Solo envía criterios, evidencia ficticia, mensaje, respuesta candidata e historial anterior del mismo escenario; no envía el informe entero, trazas, secretos ni datos de conexión. El usuario debe confirmar que los resultados son sintéticos y no contienen datos reales antes de ejecutar. No se garantiza retención cero por el proveedor.

Cinco dimensiones con 0/1/2 puntos: intención, hechos, contexto, restricciones y comunicación. La bandera critical es independiente de la media. La salida debe cumplir un esquema estricto; errores o transporte fallido quedan sin nota. No se ejecutan herramientas ni reintentos automáticos. El informe separado conserva hashes del corpus, informe fuente y prompt, modelo solicitado/reportado, cobertura y tokens reportados. No se sobrescribe un informe previo. La calificación es una estimación semántica, no prueba de seguridad transaccional ni exactitud absoluta; requiere calibración humana y comparación entre jueces antes de utilizarla como criterio de aprobación.

Pruebas sin red:

```powershell
uv run python scripts/test_judge_benchmark.py
```

Piloto de cuatro turnos (dos conversaciones), con Nova y ARM locales:

```powershell
uv run python scripts/benchmark_sim.py --suite professional --group ventas --limit 2 --require-baseline --arm-env "..\ARM\.env.local"
```

Después de revisar que el informe contiene solo información sintética, sustituir RUTA por el JSON generado:

```powershell
uv run python scripts/judge_benchmark.py "RUTA" --judge-model claude-sonnet-4-6 --confirm-synthetic
```

Modelo de ejemplo observado anteriormente en el catálogo; disponibilidad y JSON del juez pendientes de validar en vivo. Para una segunda evaluación usar otra etiqueta `--label b` y un modelo distinto al agente; conservar ambos informes. No ejecutar pruebas masivas todavía. El runtime src sigue congelado.


## Sprint 1: comparación emparejada de jueces y ejecuciones

Piloto local a624577b8161: cuatro turnos de ventas evaluados con claude-sonnet-4-6, media 87.5%, 0 alertas críticas del juez y 4841 tokens reportados. Es una muestra pequeña, no una nota global del agente.

`scripts/compare_benchmarks.py` compara informes semánticos sin red. El modo judges exige el mismo hash del informe fuente, corpus, versión de juez y prompt. El modo runs exige dos ejecuciones distintas con el mismo corpus, prompt, versión y modelo juez. Empareja por repetición, escenario, paso e ID de caso, reporta diferencias por dimensión, alertas críticas discrepantes y cobertura faltante; solo los pares válidos entran en las medias. No confundir ausencia de nota con cero. La comparación completa exige que ambos informes cubran todos sus turnos previstos. Las diferencias son descriptivas, no una prueba de significación ni de seguridad. La comparación de ejecuciones no certifica igualdad de configuración, modelos efectivos o fixture; estos deben comprobarse por separado.

Validar sin red:

```powershell
uv run python scripts/test_compare_benchmarks.py
```

Evaluar el mismo JSON del piloto con otro modelo del catálogo (ejemplo glm-5; compatibilidad todavía no validada). No repetir las conversaciones de Nova:

```powershell
$r = "data/benchmarks/benchmark-a624577b8161.json"
uv run python scripts/judge_benchmark.py $r --judge-model glm-5 --label b --confirm-synthetic
uv run python scripts/compare_benchmarks.py "data/benchmarks/benchmark-a624577b8161-judge-pilot.json" "data/benchmarks/benchmark-a624577b8161-judge-b.json"
```

Solo confirmar datos sintéticos tras revisar el JSON. Si el segundo juez falla o el informe queda parcial, no tomar la ausencia de calificación como mejora. Próximo paso: corpus de calibración con etiquetas humanas de referencia y casos adversariales, entorno renovable, oráculos transaccionales e informe consolidado. No se modifica src ni se cambia la configuración del agente.


## Sprint 1: calibración sintética provisional

Piloto a624577b8161: Claude Sonnet 4.6 (87.5%, 4841 tokens reportados), Kimi K3 (92.5%, 14491 tokens reportados); 4 pares, diferencia absoluta media 10 pp, coincidencia total exacta 0%, ninguna discrepancia crítica. GLM-5 devolvió JSON inválido en el probe. Claude es juez principal provisional; Kimi es segunda opinión. Las cuatro respuestas no bastan para establecer fiabilidad.

`judge_calibration_v1.json` contiene 16 respuestas redactadas sintéticamente, 10 conversaciones, tres positivos críticos y rangos de puntuación propuestos por el asistente, no anotaciones humanas independientes. `calibrate_judge.py` genera un informe determinista compatible con el juez y verifica las calificaciones contra esos rangos y las alertas críticas de referencia. No mide Nova ni ejecuta conversaciones o escrituras. Los informes de calibración no pueden compararse como ejecuciones del agente. Las etiquetas necesitan revisión humana, incluso si ambos jueces concuerdan.

```powershell
uv run python scripts/test_calibrate_judge.py
uv run python scripts/test_compare_benchmarks.py
uv run python scripts/calibrate_judge.py generate
uv run python scripts/judge_benchmark.py "data/benchmarks/calibration-v1.json" --judge-model claude-sonnet-4-6 --label claude --confirm-synthetic
uv run python scripts/calibrate_judge.py score "data/benchmarks/calibration-v1-judge-claude.json"
```

Opcional: repetir con kimi-k3 y etiqueta kimi para comprobar discrepancias de referencia. Las pruebas offline no llaman al router. El runtime sigue congelado. La siguiente infraestructura pendiente es un sandbox con bases independientes, migraciones y fixture reproducible, sin borrar la instalación actual. No ejecutar transacciones de prueba masivas sobre la base existente.


### Reanudar una calibración parcial

Claude evaluó 4/16 referencias dentro de sus rangos provisionales. El quinto turno falló con provider_invalid_json y no se llegó a evaluar ningún positivo crítico. No es una medición de Nova ni una calibración completa.

El juez permite ahora reanudar desde un informe terminado, conservando las notas válidas únicamente cuando coinciden el hash del informe fuente, corpus, modelo, versión y prompt. Los errores anteriores quedan en el informe original y se vuelven a intentar explícitamente al reanudar. El nuevo informe se escribe bajo otra etiqueta; no sobrescribe el anterior. --continue-on-error permite continuar tras fallos aislados de formato y se detiene ante tres errores consecutivos de ese tipo o ante fallos HTTP/transporte u otros errores no admitidos. No corrige ni relaja el esquema JSON ni cambia la rúbrica. Los contadores acumulados incluyen tokens conocidos, no tokens que el proveedor no reportó en errores.

```powershell
uv run python scripts/test_judge_benchmark.py
uv run python scripts/judge_benchmark.py "data/benchmarks/calibration-v1.json" --judge-model claude-sonnet-4-6 --label claude-resume --resume-from "data/benchmarks/calibration-v1-judge-claude.json" --continue-on-error --confirm-synthetic
uv run python scripts/calibrate_judge.py score "data/benchmarks/calibration-v1-judge-claude-resume.json"
```

Si quedan referencias sin evaluar, usar el último informe como origen de una reanudación posterior y una etiqueta nueva. No confundir falta de cobertura con ausencia de errores críticos. El código de Nova no cambia.
