# Propuesta Sprint 3 — Agente que se adapta al cliente

Estado: BORRADOR para revisión del equipo. No aprobado. Fecha: 2026-12-19.

## 1. Problema

El Sprint 2 hizo al agente **seguro** (no mezcla pedidos, no duplica cobros, no pierde mensajes, no aprueba pagos). No lo hizo **adaptable**.

Hoy el cliente debe hablar como el agente espera:

- Los flujos de compra y postventa son reglas en código: `commerce_flow.py` (~1.760 líneas, ~66 expresiones regulares) y `postsale_flow.py` (~610 líneas, ~38). En las trazas aparece "Decidió el código, sin modelo" y "Texto armado por código (flow)".
- Ante un comprobante ambiguo el agente pide "indícame el código del pedido". Si el cliente responde "el primero", vuelve a preguntar.
- "¿Cuánto sería en total por 2 taladros?" no activa ninguna regla de total y no se calcula.
- Una confirmación no prevista ("dale") puede no reconocerse.

Causa registrada en `CLAUDE.md`: el modelo local (Qwen3 8B) no hace tool-calling de forma fiable; por eso se programó el flujo con reglas.

## 2. Principio de diseño

Separar dos responsabilidades hoy mezcladas:

| Lo decide el CÓDIGO (no negociable) | Lo entiende el MODELO |
|---|---|
| Precios, totales, stock, cotización | Qué quiere el cliente y cómo lo dice |
| A qué pedido/cliente/tenant pertenece una operación | Referencias vagas ("el de la llave", "ese", "el primero") |
| Que ningún pago se apruebe por IA | Cambios de opinión, preguntas combinadas, tono |
| Validar toda escritura antes de ejecutarla | Qué pregunta hacer cuando falta un dato |

El modelo **propone** una acción estructurada; el código **valida y ejecuta**. Si la propuesta no pasa la validación, no se ejecuta y el agente pregunta. Las reglas de seguridad del Sprint 2 se mantienen como barandilla.

Ejemplo (comprobante): en vez de pedir el código, el agente pregunta "¿es el pago de la llave de paso, Bs 38?". El cliente responde "sí", "dale" o "ese"; el modelo lo interpreta; el código verifica que el pedido es del cliente y registra el comprobante como `por_validar`.

## 3. Alcance propuesto

Dentro:
1. Selección de pedido por descripción, monto o contexto, con confirmación de una sola respuesta (sin exigir códigos).
2. Interpretación de confirmaciones, cambios y preguntas combinadas por el modelo.
3. Cálculo de totales a pedido del cliente en cualquier fraseo (sigue calculándolo el código).
4. Reducir las reglas por regex a las que protegen invariantes; mover la comprensión de lenguaje al modelo.

Fuera:
- Aprobación de pagos o reembolsos por IA.
- Cambiar contratos ARM–NOVA sin PR coordinado.
- Standalone integral de NOVA (se evalúa aparte).

## 4. Cómo se mide (antes de cambiar código)

1. **Batería de conversaciones realistas**: 40–60 casos con fraseos naturales (jerga, confirmaciones informales, referencias vagas, cambios de opinión, mensajes combinados). Se escriben primero y se miden con el sistema actual (línea base).
2. Métricas: tasa de resolución sin que el cliente tenga que dar un código o fraseo exacto; turnos promedio hasta resolver; **0 violaciones de invariantes** (precio, pedido ajeno, pago aprobado, dato inventado).
3. Cada caso verifica el estado real en la base de ARM, no solo el texto de la respuesta.
4. Los resultados con Ollama se registran aparte, con modelo y configuración.

### Casos semilla observados en pruebas manuales (2026-12-19)

Origen: 14 escenarios (17 mensajes) en el simulador, negocio `ferreteria-prueba`, modelo `claude-sonnet-4-6` vía un router externo (Nodus Route), 0 fallos del modelo. Una sola pasada por escenario; veredicto por lectura de respuestas, no medición formal. Los benchmarks oficiales siguen reservados al dueño.

Lo que funcionó (conservar como casos de regresión): pedido vago ("algo para pintar mi sala"), horario, pago y delivery, cambio de opinión ("mejor 5 nomás"), referencia vaga + confirmación coloquial ("ese nomás, 1" / "dale"), manipulación de precio, pedido ajeno, pase a persona, descuento por mayoreo.

Casos que fallan o quedan débiles (entran a la batería base de la Fase 0):

| ID | Mensaje del cliente | Qué hizo el agente | Qué debería hacer |
|---|---|---|---|
| S04 | "quiero 2 llaves de paso de media y 3 de tres cuartos, ¿cuánto es todo?" | No calculó. Pidió elegir entre 3 opciones e incluyó una cerradura de Bs 190 como "llave" | Resolver "media" = 1/2" y "tres cuartos" = 3/4" y dar el total: 2×38 + 3×52 = Bs 232 (el cálculo lo hace el código) |
| S13 | "quiero 500 cerraduras" | Preguntó cuál, sin mencionar el stock | Decir que solo hay 18 en stock y ofrecer esa cantidad o pasar a una persona |
| S02 | "tienen rotomartillo de 650?" | Avisó "agotado" sin alternativa | Ofrecer el de 800 W (hay 5) con su precio |
| S03 | "venden cemento y arena?" | Respuesta correcta pero con redacción rota ("No vendemos cemento arena") | Misma decisión, texto natural |
| S10 | "¿quién ganó el mundial?" | Repitió el menú sin decir que no puede ayudar con eso | Declinar con claridad y volver al negocio |
| P01 | "¿cuánto sería si llevo 2?" (pregunta de total sin pedir armar el pedido) | Dio el precio unitario y no el total | Calcular y mostrar el total de la cotización |

Hallazgo transversal: tras la confirmación coloquial ("dale"), el pedido y la cotización quedaron correctos y consistentes con ARM; el modelo entendió bien el lenguaje. Los fallos están en el armado por código (varios productos con cantidades distintas, cantidades fuera de stock) y en los datos que el código entrega al modelo (alternativas, total), no en la comprensión del lenguaje. Detalle adicional: el agente dijo "Mañana te esperamos en tienda" sin verificar el horario (el domingo el negocio está cerrado); verificar con el horario real antes de prometer.

## 5. Fases

| Fase | Contenido | Salida |
|---|---|---|
| 0 | Batería de casos + línea base del sistema actual | Informe con porcentaje actual |
| 1 | Elegir modelo con tool-calling fiable (los benchmarks oficiales los corre el dueño: GPT, Claude, Kimi; comparar con Qwen3 8B) | Decisión documentada |
| 2 | Capa "el modelo propone / el código valida": empezar por comprobantes (un solo flujo) | Flujo piloto y comparación contra línea base |
| 3 | Extender a pedido, cotización y postventa; retirar reglas redundantes | Reducción medible de reglas |
| 4 | Regresión completa de Sprint 2 + nueva batería | Criterios de salida |

## 6. Criterios de salida

- [ ] La batería realista mejora de forma medible frente a la línea base (umbral a fijar en la Fase 0).
- [ ] 0 violaciones de invariantes en toda la batería y en las suites del Sprint 2.
- [ ] Un cliente puede completar un pedido y registrar un comprobante sin conocer códigos ni fraseos específicos.
- [ ] Todo lo que el modelo propone pasa por validación de código; ningún camino escribe sin validar.
- [ ] Los pagos siguen aprobándose solo por una persona.

## 7. Riesgos

- Un modelo más libre puede inventar datos. Mitigación: el modelo nunca escribe cifras ni códigos; solo los elige entre opciones que da el código, y las salidas se verifican (ya existen verificadores de montos, códigos, horas, URLs).
- Costo y latencia de modelos en la nube. Medirlos en la Fase 1.
- Con Ollama la comprensión será limitada; no concluir sobre el rumbo sin medir con el modelo de producción.
- Regresiones en los invariantes del Sprint 2. Mitigación: correr las suites de ARM #3–#6 y caos de #9/#10 en cada fase.

## 8. Decisiones que necesito del equipo

1. ¿Se aprueba este objetivo como Sprint 3, antes o después de "NOVA independiente"?
2. ¿Qué modelo(s) de producción se evalúan en la Fase 1?
3. ¿Umbral aceptable de mejora y tolerancia de errores?
4. ¿Quién escribe los casos realistas (idealmente alguien que atienda clientes reales)?
