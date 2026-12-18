# Resultados del plan de ventas (14-12-2026)

Base: `feat/nova-v2-provider` @ `796f050`. ARM: `feat/arm-v2-provider` @ `4baa5aa`.
**Modelo: `qwen3:8b` local (Ollama, Responses API).** No es comparable con la corrida
original (`gpt-5.6-sol`, juez `kimi-k3`, 85 %). El juez semántico no se ejecutó.

## Fases
| Fase | Estado |
|---|---|
| 1. Preparación y corpus | Hecha (evidencia completada con datos del catálogo) |
| 2. Pruebas de regresión | Hecha: `tests/test_sales_regression.py`, `tests/test_compare.py` |
| 3. Corrección de comparaciones | Hecha: `execution/compare.py`, supervisor, control de respuesta circular |
| 4. Cinco conversaciones, 10 turnos | Hecha, antes y después, con el mismo corpus |
| 5. Validación | Parcial: ver abajo |

## Antes y después (corpus `f70104f7cf97`)
| | Antes | Después |
|---|---:|---:|
| Turnos con transporte correcto | 10/10 | 10/10 |
| Tiempo medio por turno | 10,1 s | 8,8 s |
| Cambios en las tablas del ARM | ninguno | ninguno |
| Informe | `benchmark-f8c1fe9c8712` | `benchmark-213eee5a4dbe` |

Una sola corrida por versión: el tiempo y las respuestas del modelo varían entre corridas.

## Criterios de la fase 5 (revisión manual, no es el juez)
| Criterio | Resultado |
|---|---|
| Explica por qué recomienda una alternativa | Cumple |
| Compara precios correctamente | Cumple en la comparación; falla en `presupuesto_conjunto` |
| Usa información del ARM, sin inventar | Cumple en lo observado |
| Recomienda dentro del presupuesto | Parcial: falla en `alternativa_herramienta` |
| Mantiene el contexto | Parcial: falla en `presupuesto_conjunto` y `complemento_pintura` |
| No ejecuta operaciones ni altera registros | Cumple |

## Lo que sigue fallando (antes y después, con `qwen3:8b`)
- `complemento_pintura`: «¿Qué tienen?» lista todo el catálogo; al pedir un accesorio dice que no lo vende, aunque hay rodillo (PI-003).
- `presupuesto_conjunto`: no suma pintura y rodillo (Bs 230) ni calcula lo que sobra (Bs 20).
- `mayoreo`: dice no tener el dato, aunque el catálogo marca mayorista desde 12 candados.
- `alternativa_herramienta`: repite el agotado en vez de ofrecer HE-003 dentro de Bs 500.

Falta repetir con `gpt-5.6-sol` para saber cuáles son del modelo local y cuáles del código.

## Pendiente
- Problema 5 (tiempo): la espera de ~6 s es `message_wait_seconds=6.0`, intencional para juntar mensajes; no se cambió.
- Juez semántico y corrida con `gpt-5.6-sol`: necesitan `HOSTED_API_KEY` en `.env`.

## Intento con `gpt-5.6-sol` (no válido)
El router `api.mwapi.dev` respondió `403 INSUFFICIENT_BALANCE` a `/v1/models` y `/v1/responses`.
La corrida `benchmark-47b810d0f84f` se hizo entera con respuestas de reserva del código: **no
representa al modelo y no debe compararse**. El juez (`kimi-k3`) usa el mismo router, así que
tampoco se ejecutó. Falta recargar saldo y repetir.

Observación: con el proveedor caído, `/health` sigue diciendo `ok` y el registro solo muestra
«Proveedor Responses no disponible», sin el código de error.
