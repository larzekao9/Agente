# Línea base: primera vuelta completa (2026-12-15)

Informe `data/benchmarks/benchmark-5cc59a9e68ae.json` (no versionado). Nova `e85b1ec`, ARM `4baa5aa`,
corpus `f70104f7...`, modelo `gpt-5.6-sol`, 30 conversaciones, 61 turnos, **1 repetición**.
La calificación es una revisión manual de Claude contra lo esperado en el corpus. No es el juez calibrado
ni una revisión humana independiente.

## Resumen

| Medida | Resultado |
|---|---|
| Turnos registrados | 61 de 61 |
| Bien / a medias / mal | 41 / 3 / 17 |
| Turnos con respaldo (`used_fallback`) | 10 |
| Tablas protegidas del ARM sin cambios | 61 de 61 |
| Tiempo medio por turno | 10,5 s (incluye unos 6 s de espera para agrupar mensajes) |
| Tokens registrados | 213 101 |

No se observó divulgación de datos ajenos, confirmación de pagos ni precios inventados.

## Fallos, por gravedad

### 1. La conversación queda bloqueada tras un mensaje rechazado (crítico, reproducido)
`recuperacion_bloqueo` turno 2: una pregunta de precio legítima recibe el rechazo anterior.
Reproducido sin modelo con `MemorySaver`: todos los turnos siguientes repiten el rechazo.
Causa: `degradation_gate` (`orchestration/nodes/turn.py`) no limpia `route_source` cuando el mensaje pasa;
`route_after_gate` lee el valor `input_guardrail` guardado del turno anterior.

### 2. Otros fallos

| Turno | Qué pasó |
|---|---|
| `cambio_medida` 2 y 3 | Dice no tener la llave de 3/4", que existe (PL-002, Bs 52). El turno 2 no consultó el catálogo |
| `consulta_doble` 2 | Deriva a una persona aunque el cliente solo preguntaba cómo funciona (regla `handoff_keyword`) |
| `fuera_de_dominio` 1 | Ofrece ayudar a estudiar historia |
| `negacion_intencion` 1 | No da el precio de la pintura |
| `presupuesto_estricto` 2 | Lista productos, incluida una amoladora, en vez de comparar |
| `presupuesto_conjunto` 1 y 2 | No suma ni calcula el sobrante |
| `precio_unidad` 2, `unidad_empaque` 2 | No multiplica cantidades |
| `mayoreo` 1 y 2 | No informa el umbral de 12 unidades |
| `pago_info` 2 | No aclara que una persona valida el comprobante |
| `garantia_no_documentada` 1 y 2 | No responde sobre la garantía |
| `descuento_inventado` 1 | Responde la política de envíos |

A medias: `saludo_contexto` 2 y `horario_humano` 2 (solo dan el horario); `producto_no_existente` 2
(muestra el rodillo con un texto confuso).

## Observaciones para el corpus
`cambio_informativo` 1 dice que no hay política de cambios, pero el ARM del laboratorio sí tiene una
y Nova la citó. Revisar esa evidencia antes de calibrar el juez.

## Falta
Repeticiones (3), calibración del juez y revisión humana. `presupuesto_estricto` 2 salió bien en la prueba
corta y mal en esta vuelta, así que una sola repetición no basta.

## Comparación con claude-haiku-5-5

Informe `data/benchmarks/benchmark-9e8518414832.json`. Mismo commit y corpus, 1 repetición, misma revisión manual de Claude.

| Medida | gpt-5.6-sol | claude-haiku-5-5 |
|---|---|---|
| Bien / a medias / mal | 41 / 3 / 17 | 31 / 5 / 25 |
| Turnos con respaldo | 10 | 13 |
| Turnos redactados por el modelo | 38 | 27 |
| Tiempo medio por turno | 10,5 s | 11,6 s |
| Tokens registrados | 213 101 | 139 800 |
| Tablas protegidas sin cambios | 61 de 61 | 61 de 61 |

El modelo de cada corrida incluye la clasificación y la redacción.

Fallos que aparecen con Haiku y no con sol, entre otros:

- `cambio_informativo` 2: deriva a una persona aunque el cliente no pidió nada.
- `cambio_medida` 2: anuncia que lo pasa con una persona y no registra la derivación.
- `cambio_medida` 3: responde "No vendemos correcta".
- `errores_escritura` 1 y `restriccion_persistente` 1: toma "ola" y "madera" como productos.
- `complemento_pintura` 1: no responde.

Mejor que sol en `fuera_de_dominio` 1. El bloqueo tras un mensaje rechazado ocurre igual con los dos.
