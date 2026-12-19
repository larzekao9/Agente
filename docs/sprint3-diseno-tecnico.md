# Sprint 3 — Diseño técnico por fases (BORRADOR)

Estado: borrador para revisión del equipo. No aprobado. Complementa `docs/propuesta-sprint-3-agente-adaptativo.md`.
Base de lectura: rama `feat/nova-v2-provider`, commit `44cc73f`. Fecha: 2026-12-19.

Alcance de la verificación: este documento sale de **leer el código y de 14 escenarios manuales** (una pasada, modelo `claude-sonnet-4-6` por un router externo). No se ejecutó la suite de pruebas para redactarlo. Cada causa raíz se marca como **leída en código** o **inferida**.

## 1. Cómo funciona hoy (lo que importa para este sprint)

```
mensaje → degradation_gate → router (HybridRouter) → supervisor → especialistas (ventas / atención / pagos / postventa)
        → writer (redacta) → verificador de salida (output_verifier) → WhatsApp
```

Dos correcciones a la propuesta inicial, que decía que "el modelo no decide":

1. **El modelo ya decide qué hacer.** `execution/brain.py::decide_turn` le muestra la situación (carrito, opción pendiente, productos vistos, últimos 6 mensajes) y recibe JSON con acciones de un **catálogo cerrado** (`ActionName`, 27 valores: 26 que elige el modelo, como `agregar`, `cambiar_cantidad`, `confirmar`, `buscar`, `horario`, `persona`, más `resto`, que solo pone el código). `run_cart_actions` las aplica contra ARM. Es decir, el patrón "el modelo propone, el código ejecuta" **ya existe**. Sprint 3 lo completa y lo ajusta, no lo introduce.
2. **Sobre ese modelo hay una capa grande de parches.** `brain.py::correct_actions` (docstring: "errores conocidos del modelo pequeño") reescribe decisiones del modelo con 11 ramas de primer nivel de expresiones regulares (varias con sub-condiciones, unas 56 líneas). Se escribió para `qwen3:8b`. No sabemos cuántas de esas ramas ayudan o estorban con un modelo mayor.

Lo que sigue siendo código puro (y debe seguir siéndolo): totales y cotización (ARM), stock, pertenencia del pedido, aprobación de pagos.

Lo que es regla léxica y es donde fallan los casos de prueba:
- Resolución de productos: `commerce_flow.py::product_tokens` / `pick_product` / `_haystack` y `brain.py::is_grounded`.
- Extracción del destino de un comprobante: `orchestration/nodes/specialists.py::_extract_receipt_target` (solo regex).
- Detección de "¿cuánto sería todo?": `_WHOLE_TOTAL_RE` en `correct_actions`.

## 2. Diagnóstico por caso

| Caso | Mensaje | Causa raíz | Evidencia |
|---|---|---|---|
| S04 | "2 llaves de media y 3 de tres cuartos, ¿cuánto es todo?" | El modelo escribe el producto como lo dijo el cliente ("llave paso media"). `pick_product` exige que **todos** los tokens estén en `_haystack` (nombre+marca+categoría+id). "media" no está en "Llave de paso de bola 1/2" (está "1/2"). Sin coincidencia exacta cae a `candidates[:3]` y pregunta, mezclando una cerradura | Leída en código (`commerce_flow.py:396-410`) + reproducida manualmente |
| S13 | "quiero 500 cerraduras" | La desambiguación se arma antes de mirar stock; `_stock_problem` actúa después. Además las opciones incluyen un candado no pedido | Leída en código (`brain.py::run_cart_actions`) + reproducida |
| P01 | "si llevo 2, ¿cuánto sería todo junto?" (sin carrito) | `_WHOLE_TOTAL_RE` convierte el mensaje en `ver_carrito`; con carrito vacío se pierde el "2" y no se cotiza | Leída en código (`correct_actions`) + reproducida |
| S02 | "¿tienen rotomartillo de 650?" | Producto agotado: los hechos que recibe el redactor no traen alternativas con stock | **Inferida** (no se leyó el flujo de búsqueda completo) |
| S03 | "¿venden cemento y arena?" | Plantilla "No vendemos {palabras}" con palabras extraídas del mensaje | **Inferida**; ubicar en `search_catalog_outcome` |
| S10 | "¿quién ganó el mundial?" | Acción `conversar` → plantilla que repite el menú sin declinar | **Inferida** |
| Comprobante | "el primero" tras una pregunta de aclaración | `_extract_receipt_target` solo reconoce códigos `P-0000` y palabras fijas (envío/productos). "el primero" se vuelve a preguntar | Leída en código |
| Promesa | "Mañana te esperamos en tienda" siendo domingo | El redactor la generó sin contrastar con el horario real del negocio | Reproducida; mecanismo **no investigado** |

## 3. Invariantes (no negociables, vigilados por pruebas)

1. El modelo nunca escribe precios, totales, códigos de pedido ni ids que no estén en una lista que entregó el código. Todo id o índice que proponga se valida contra esa lista.
2. Toda escritura pasa por ARM con `tenant_id` y `resource_id` decididos por el servidor.
3. Ningún pago se aprueba por IA. Los comprobantes quedan `por_validar`.
4. El agente no asocia un comprobante a un pedido sin que el cliente lo confirme o lo identifique de forma inequívoca (ARM #6).
5. Las suites del Sprint 2 (ARM #3 a #6, caos de inbox #9/#10, hechos comerciales #11) deben seguir en verde en cada fase.
6. Con el modelo caído el sistema degrada a texto de código (comportamiento actual), no a error.

## 4. Fases

### Fase 0 — Medición y línea base
Objetivo: saber dónde estamos antes de tocar nada.

- **Reutilizar la infraestructura de Sprint 1**, no crear otra: `scripts/benchmark_sim.py`, `benchmark_cases.py`, `benchmark_corpus.py`, `benchmark_corpus_v1.json` (4 escenarios, **no modificar**: es la línea base del dueño), `benchmark_arm_state.py` (`ArmObserver`, compara estado en ARM), `judge_benchmark.py`, `score_benchmark.py`, `compare_benchmarks.py`.
- Crear `scripts/benchmark_corpus_v2.json` con 40–60 casos realistas y un grupo nuevo en `benchmark_cases.py` (p. ej. `REALISTA`). Semillas: S01–S14 y P01 de la propuesta, más variantes (jerga boliviana, "dale/ya pues/mándale", varios productos con cantidades distintas, cantidades fuera de stock, agotados con alternativa, comprobante ambiguo y "el primero", cambios de opinión).
- Cada caso declara resultado esperado **en el estado de ARM** (pedido, cotización, comprobante, tarea humana) y no solo en el texto.
- Instrumentación (solo registro, sin cambiar comportamiento): contador por rama de `correct_actions` que se disparó y si cambió la acción. Salida a `trazas`/log estructurado.
- Ejecutar con `qwen3:8b` (Ollama) en un sandbox nuevo del perfil `s2-guardrail`. Una pasada con modelo hosted solo con autorización y tope de gasto.
- Salida: informe por caso, con las **violaciones de invariantes primero**.

Archivos: `scripts/benchmark_corpus_v2.json`, `scripts/benchmark_cases.py`, `src/nova/execution/brain.py` (contadores), `tests/test_benchmark_*.py`.
Criterio de salida: línea base reproducible (misma semilla, mismo resultado) y lista de causas por caso.

### Fase 1 — Ablación de parches y elección de modelo
Objetivo: decidir con datos qué parches sobran y qué modelo usar.

- Flag `BRAIN_CORRECTIONS=full|minimal|off` en `config.py`. `full` = comportamiento actual. `minimal` = solo ramas que protegen invariantes. `off` = sin correcciones.
- Correr la batería de la Fase 0 por (modelo × flag) y comparar. Matriz de decisión: aciertos, violaciones de invariantes, latencia, costo por conversación.
- **Nombre del modelo (verificado en código):** `decide_turn` pasa `settings.ollama_chat_model`; en modo `responses`, `models_gateway.py` (339–350) traduce los nombres históricos: el del router va a `hosted_router_model` y cualquier otro a `hosted_model`. Aun así, registrar en cada corrida el modelo realmente usado (campo `model_used` de las trazas) para que el informe no dependa de esa traducción.
- Evaluar salida estructurada: hoy se usa `response_format: json_object` y `parse_actions` tolera varios formatos mal escritos. Si el proveedor soporta JSON Schema, definir el esquema de `Action` y retirar los parches de `parse_actions`. Solo si el proveedor lo soporta (verificar).
- Los benchmarks oficiales (GPT-5.6-sol, Claude Sonnet, Kimi) los corre el dueño en las condiciones del Sprint 1; esta fase no los sustituye.

Archivos: `src/nova/config.py`, `src/nova/execution/brain.py`, `src/nova/infra/models_gateway.py`.
Criterio de salida: decisión documentada de modelo(s) y de qué ramas de `correct_actions` se retiran, con la evidencia de la matriz.

### Fase 2 — Resolución de productos asistida (casos S04, S13)
Objetivo: que "2 de media y 3 de tres cuartos" se resuelva sin pedir al cliente que elija entre lo que ya dijo.

Nuevo módulo `src/nova/execution/product_resolver.py`.

1. **Vocabulario (código, determinista).** Normalizar medidas habladas antes de comparar: "media" → `1/2`, "tres cuartos" → `3/4`, "un cuarto" → `1/4`, "pulgada(s)" → `"`. Sinónimos del rubro ya existentes en `rubros/`. Si queda un único candidato exacto, se elige como hoy.
2. **Elección asistida (modelo, solo si queda ambiguo).** Entrada: frase del cliente + lista cerrada de candidatos de `buscarProductos` (máx. 8: id, nombre, precio, stock). Salida JSON: `{"producto_id": "<id de la lista>" | null, "confianza": "alta"|"media"|"baja"}`. El código valida `producto_id ∈ candidatos`; si es `null`, confianza `baja` o el id no está en la lista, se cae a la desambiguación actual.
3. **Guardia de stock antes de desambiguar.** Si `cantidad > stock`: informar el stock disponible y ofrecer esa cantidad o pasar a una persona. Los candidatos irrelevantes (otra categoría) no se ofrecen como opciones.
4. Contrato interno: `ResolvedItem(producto_id, nombre, cantidad, motivo)` y `Disambiguation(opciones)`. Los totales siguen saliendo de `cotizarCarrito` / `emitirCotizacion` (ARM), nunca del modelo.

Archivos: `src/nova/execution/product_resolver.py` (nuevo), `commerce_flow.py` (`pick_product`, `build_cart_outcome`), `brain.py` (`run_cart_actions`), `tests/test_product_resolver.py` (nuevo).
Pruebas RED primero: S04 (esperado Bs 232), S13 (aviso de stock 18), pruebas unitarias del vocabulario, y regresión de `test_brain.py` y `test_commerce_flow.py`.
Criterio de salida: S04 y S13 pasan en la batería; 0 violaciones de invariantes; sin regresión en `test_commerce_flow.py`.

### Fase 3 — Totales hipotéticos, alternativas y promesas (P01, S02, S03, S10, "mañana")

- **Cotización sin carrito (P01).** Nueva acción `cotizar {producto, cantidad}` en `ActionName`, `ACTION_INTENT`, `_PROMPT` y `run_cart_actions`. Usa `cotizarCarrito` de solo lectura (`read_only`): no crea carrito ni cotización persistida; responde "Si llevas 2: Bs 840". En `correct_actions`, la rama `_WHOLE_TOTAL_RE` con carrito vacío y producto+cantidad nombrados produce `cotizar` en vez de `ver_carrito`.
- **Alternativas con stock (S02).** Cuando un producto buscado tiene stock 0, el código añade a los hechos del turno hasta 2 alternativas de la misma categoría con stock > 0 (nombre y precio reales). El verificador de salida exige que el texto incluya al menos una alternativa o un aviso de que no hay.
- **Textos (S03, S10).** Reemplazar las plantillas rotas por redacción natural con los mismos datos; `conversar` fuera de tema debe declinar con claridad y volver al negocio.
- **Promesas de horario.** Añadir una regla al verificador (`execution/output_verifier.py`): frases con "hoy/mañana/domingo/a las X" se contrastan con el horario de `informacionNegocio`; si el negocio está cerrado ese día, se bloquea y se reescribe. (Mecanismo del caso observado: investigar en esta fase.)

Archivos: `brain.py`, `commerce_flow.py`, `execution/output_verifier.py`, `execution/nlu_nlg.py`, `orchestration/nodes/writer.py`, tests correspondientes.
Pruebas RED primero: P01, S02, S03, S10 y una prueba de "mañana es domingo y el negocio cierra".
Criterio de salida: casos pasan; el verificador no genera falsos bloqueos en la batería de regresión.

### Fase 4 — Comprobantes por descripción
Objetivo: que "el primero", "el de la llave" o "el de 38" resuelvan la ambigüedad sin pedir el código.

- Hoy: `_extract_receipt_target` (regex). Nuevo paso en `_clarify_receipt_facts`: se enumeran los candidatos (índice, código, monto, resumen) y el modelo devuelve `{"indice": n | null}`; el código exige un candidato válido. Si es `null`, se vuelve a preguntar con una lista **con nombres de producto**, no solo códigos.
- Una coincidencia solo por monto puede **sugerirse** ("¿es el de Bs 38, la llave de paso?") pero requiere un "sí" del cliente; no se asocia automáticamente (ARM #6 se mantiene).
- **Posible cambio de contrato ARM (pregunta abierta):** hoy `candidatos` trae `pedidoCodigo`, `concepto`, `montoBs`. Para mostrar productos hace falta un resumen de líneas. Si ARM no lo da, requiere PR coordinado en ARM y regenerar `contracts/arm-api-v1.schema.json` y `src/nova/arm/schemas.py` (probar ambos lados).

Archivos: `orchestration/nodes/specialists.py`, `arm/schemas.py`, (posible) ARM `models/pagos.ts`, `tests/test_receipt_ambiguity.py`, `scripts/e2e_arm_comprobantes.py`.
Criterio de salida: "el primero", "el de la llave" y "el de 38" resuelven; ningún caso asocia un comprobante sin confirmación; E2E contra ARM real en sandbox nuevo en verde.

### Fase 5 — Limpieza, regresión y cierre
- Retirar las ramas de `correct_actions` que la Fase 1 demostró innecesarias (cada retiro con su prueba).
- Regresión completa: suites ARM #3–#6 y pagos en sandboxes nuevos, `chaos_inbox.py` (#9/#10), pruebas de #11, `ruff`, `mypy`, `pytest` offline comparado con la línea base de 29 fallos de entorno.
- Repetir la batería y comparar con la Fase 0 (`compare_benchmarks.py`).
- Documentar resultados por modelo y configuración; los benchmarks oficiales los registra el dueño.

## 5. Orden, dependencias y riesgos

- Orden: 0 → 1 → 2 → 3 → 4 → 5. Las Fases 2, 3 y 4 son independientes entre sí tras la Fase 1 y pueden ir en PR separados; la Fase 4 depende de la decisión sobre el contrato ARM.
- Un PR por fase, con RED, GREEN y evidencia. Sin merge automático.
- Riesgo: retirar parches regresa errores que el modelo pequeño cometía. Mitigación: `BRAIN_CORRECTIONS` como interruptor y la batería como red.
- Riesgo: la elección asistida añade una llamada al modelo (latencia y costo). Mitigación: solo se invoca cuando el código no resolvió; medir en la Fase 1.
- Riesgo: un modelo hosted por un router intermedio es lento o intermitente (observado: 1,8 s a 79 s en la misma tarde). Medir latencia y errores en la Fase 1; no usar un intermediario sin SLA para el piloto.
- Riesgo: datos de clientes pasan por un tercero. Usar solo datos sintéticos hasta revisar privacidad.

## 6. Criterios de salida del Sprint 3

- [ ] Batería v2 (40–60 casos) ejecutada con línea base y comparación final.
- [ ] 0 violaciones de invariantes en la batería y en las suites del Sprint 2.
- [ ] S04, S13, P01, S02 y los casos de comprobante por descripción pasan.
- [ ] Un cliente completa pedido y comprobante sin conocer códigos ni fraseos fijos.
- [ ] Decisión documentada de modelo y de parches retirados, con matriz de evidencia.
- [ ] Pagos solo aprobados por una persona.

## 7. Preguntas abiertas para el equipo

1. ¿Sprint 3 va antes o después de "NOVA independiente"?
2. ¿Qué modelos de producción entran en la Fase 1 y con qué proveedor estable?
3. ¿Se acepta un cambio de contrato ARM (resumen de líneas en `candidatos`)?
4. ¿Qué umbral de mejora se considera suficiente y qué tolerancia de errores?
5. ¿Quién redacta los casos realistas (idealmente alguien que atienda clientes)?
6. ¿Se mantiene `qwen3:8b` como modo local de desarrollo con `BRAIN_CORRECTIONS=full`?

## 8. Qué no está verificado

- No se ejecutó `pytest` ni las suites para redactar esto.
- Causas marcadas "inferida": S02, S03, S10 y el mecanismo de "mañana".
- Los resultados manuales son de una sola pasada por caso, con veredicto por lectura, no medición formal.
- No se verificó si `buscarProductos` devuelve stock y atributos completos (se asume que sí por los resultados del simulador; confirmar).
