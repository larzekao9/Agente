# Plan: atención que no se traba

Fecha: 2026-12-13 · Estado: **propuesta, nada implementado todavía**

## Objetivo

Que la conversación nunca muera ni entre en bucle. Si el cliente escribe algo raro, insulta, cambia
de tema o falla el ARM, Nova vuelve al último punto que iba bien y ofrece un paso siguiente.

**Dentro:** especialista de atención, su conexión con el ARM y el paso a una persona.
**Fuera:** pagos, comprobantes, postventa y commits (todo sigue local).

## Reglas que deben cumplirse siempre

1. Nunca se envía dos veces seguidas la misma respuesta.
2. Toda respuesta deja un siguiente paso (una pregunta, opciones o una persona).
3. Un mensaje que no se entiende no borra el tema, el carrito ni la pregunta pendiente.
4. Precios y stock salen solo del ARM en el momento. No se guardan para contestar después.
5. Las decisiones de rescate las toma el código, no qwen3.

## Lo que se observó (pruebas con qwen3 real y ARM en modo solo lectura)

| Situación | Qué pasa hoy |
|---|---|
| `jsjsjs`, `asdf` | «¿En qué puedo ayudarte?», sin retomar el tema |
| `dame la otra`, `no se`, `no mejor no` | Repite la misma lista |
| `cuanto la primera` | Muestra las dos en vez de responder esa |
| `quiero cancelar` sin pedido | «Lo siento, ¿en qué puedo ayudarte?» |
| `pollo` | «No encontré productos activos que coincidan con tu búsqueda» |
| `dame 2` con dos bisagras a la vista | Elige la de 3" sin preguntar |
| ARM apagado | «No pude consultar» a cada producto; tampoco da el horario |
| Pedir una persona | Nova calla hasta que se cierre la atención, sin límite de tiempo |

Lo que ya funciona: tras un insulto o un producto que no existe, «lo que estábamos viendo» se
recupera.

---

## Fase 1. Que nunca se trabe

No necesita cambios en el ARM.

### 1.1 Punto seguro

Guardar en el estado de la conversación (`orchestration/state.py`) lo último que iba bien:

- `ancla`: tema (productos vistos, elección pendiente, carrito o dato del negocio) y la pregunta que
  quedó abierta.
- `tropiezos`: cuántos mensajes seguidos no se pudieron resolver. Vuelve a 0 con el primero que sí.

El ancla solo se actualiza en turnos resueltos, así un mensaje raro no la pisa.

### 1.2 Escalera de rescate

| Tropiezo | Respuesta |
|---|---|
| 1 | «No te entendí. Estábamos con las bisagras, ¿la de 3" o la de 4"?» |
| 2 | Opciones numeradas: las del ancla y «otra cosa» |
| 3 | Ofrecer una persona, sin insistir con la pregunta anterior |

Sin ancla (inicio de la charla): decir qué vende el negocio y preguntar qué busca.

Un saludo, un «gracias» o una pregunta de horario no cuentan como tropiezo. Un insulto recibe una
disculpa corta y vuelve al ancla.

### 1.3 No repetir

Antes de enviar, el código compara con la respuesta anterior (texto normalizado). Si es igual, pasa
al siguiente escalón.

### 1.4 Referencias

- «la primera», «la segunda», «la otra», «la de 4», «esas»: responder sobre ese producto del ancla.
- Si la referencia puede ser dos productos («dame 2»), preguntar cuál. Toca también ventas
  (`execution/brain.py`, `execution/commerce_flow.py`).

### 1.5 Siempre una salida

- No lo venden: «No vendemos pollo. Tenemos herramientas, pintura, bisagras…», con las categorías
  reales del ARM.
- Cancelar sin pedido: «No tienes pedidos para cancelar», y volver al ancla.
- Texto sin sentido: no repetir el nombre del negocio.

### 1.6 Arreglos de redacción pendientes

- `tidy_draft` junta las líneas («Te atiende…» pierde su renglón).
- La frase de qwen3 todavía copia la descripción que sale debajo.
- qwen3 afirma usos que la descripción no dice («ideal para tornillos»).

**Archivos:** `orchestration/state.py`, `orchestration/graph.py`, `execution/nlu_nlg.py`, y un módulo
nuevo `execution/rescate.py` para la escalera.

**Se da por terminada cuando:**

- La charla `hola, tenes bisagras?, jsjsjs, cuanto la primera, pollo, eres un inutil, dame la otra,
  no se, quiero cancelar, asdf` no repite ninguna respuesta y cada una tiene un siguiente paso.
- Tras tres mensajes sin sentido ofrece una persona y conserva carrito y tema.
- La conversación de prueba actual sigue en 31 de 31 y las pruebas automáticas pasan.

---

## Fase 2. Cuando falla el ARM

### 2.1 Responder lo que no cambia

Guardar en memoria, por negocio, la última respuesta buena de `informacionNegocio` y
`consultarPoliticas` (vigencia propuesta: 1 hora). Con el ARM caído se contesta horario, dirección y
políticas con eso.

No se guardan catálogo, precios, stock, cuentas de pago ni QR.

### 2.2 Decir la verdad y conservar el tema

- Primera vez: «No puedo confirmar precios ahora. Dejo anotado que buscas bisagras».
- Segunda vez: otra frase, con lo que sí puede contestar.
- Al volver el ARM: retomar desde el ancla.

### 2.3 Errores que no son caída

Revisar qué se responde ante error 4xx, respuesta que no cumple el contrato y demora del modelo. Hoy
la espera máxima del ARM es 10 s con hasta 2 reintentos de lectura: medir cuánto espera el cliente y
ajustar.

### 2.4 Contrato

El contrato está en `contracts/arm-api-v1.schema.json`. No se encontró copia en la carpeta del ARM,
así que falta confirmar que ambos lados coincidan.

**Archivos:** `arm/client.py`, `execution/nlu_nlg.py`, `orchestration/graph.py`.

**Se da por terminada cuando:** con el ARM apagado, pregunta horario y lo recibe; pregunta un precio
dos veces y recibe dos respuestas distintas sin cifras; al encender el ARM, la charla sigue donde
estaba.

---

## Fase 3. El paso a una persona

Hoy, tras pasar a una persona, Nova calla hasta que llega `atencion_finalizada` desde el ARM (o se
reactiva desde el simulador). Según el código, si el aviso al ARM falla, igual calla y nadie se
entera. Esto se leyó en el código, no se provocó en vivo.

### 3.1 Aviso que no llega

Si `pedirPersona` falla: no silenciar la conversación, decirlo al cliente, guardar el pedido de ayuda
y reintentar.

### 3.2 Nadie atiende

El ARM no avisa cuando alguien toma la conversación: solo cuando la termina. Con un reloj solo, Nova
podría interrumpir a la persona que está respondiendo. Dos opciones:

| Opción | Qué implica |
|---|---|
| **A (recomendada)** | El ARM agrega el evento `atencion_tomada`. Sin él tras 15 min, Nova vuelve a ayudar |
| B | Sin cambios en el ARM: tras 15 min Nova envía un solo aviso de espera y sigue callada |

La hora del pase ya queda en `conversations.updated_at`. Sin una tarea programada, el plazo se revisa
cuando el cliente vuelve a escribir.

**Archivos:** `security/handoff.py`, `channel/dispatcher.py`, `channel/arm_events_router.py` y, con la
opción A, el repositorio del ARM y el contrato.

**Se da por terminada cuando:** ningún camino deja al cliente sin respuesta y sin nadie avisado.

---

## Decisiones tuyas

| Decisión | Fase | Propuesta |
|---|---|---|
| Plazo sin que nadie atienda | 3 | 15 minutos |
| Opción A o B | 3 | A |
| Cambiar la regla RF-14 (Nova deja de responder) | 3 | Sí, solo si nadie tomó la conversación |

## Cómo se prueba

Cada situación de la tabla se convierte en una prueba en `tests/test_rescate.py` y en un turno de
`scripts/eval_conversations.py`. Las pruebas en vivo usan el ARM en solo lectura: no crean pedidos.

## Límite conocido

qwen3 no redacta siempre igual. Por eso el rescate es de código: la redacción puede variar, pero la
conversación no debe depender de ella para seguir.
