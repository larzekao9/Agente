# ADR-004 — Publicación atómica de turnos por etapas

Estado: propuesta, no implementada. Bloquea autorización de caos del plan NOVA V2.
Base revisada: 63231b2d6c5d3e15ac4e0467cf9b626f0623799d.

## Hallazgos
- turn_service.py: _claim_inbox confirma el lease en una transacción corta; process_conversation_turn abre otra conexión, vincula AsyncPostgresSaver a ella y confirma al terminar dispatcher. _bound_transaction limita tiempos pero no elimina I/O bajo transacción.
- dispatcher.py: process_conversation_inbox adquiere advisory lock transaccional, obtiene lote, evalúa handoff, descarga medios, ejecuta handler y publica respuesta.
- graph.py: open_postgres_graph(conn=...) usa AsyncPostgresSaver(conn); quitar conn haría visibles checkpoints de turnos fallidos.
- inbox_state.py: register_attempt usa lock y lease por mensajes, pero Attempt.ids/attempts no son por sí solos un fencing token inequívoco para publicar o registrar fallos tardíos.
- _related_past también combina DB y embeddings externos; revisar index_conversation/search_conversation por separado.

## Decisión propuesta
1. Introducir claim durable de conversación con generación monotónica y lote exacto, vinculado al tenant. Mantener lease y deadline. Toda publicación/fallo verifica generación y lote; un worker obsoleto no modifica un turno posterior.
2. Preparación corta: capturar estado confirmado, versión de conversación/handoff, lote y contexto. No incluir mensajes llegados después del claim. Separar descarga, transcripción y embeddings de transacciones; almacenar resultados solo con validación de propiedad.
3. Ejecutar LangGraph sobre staging aislado por intento, inicializado desde checkpoint confirmado. Evaluar saver en memoria con reproducción de escrituras o namespace temporal persistente; no elegir hasta comprobar API exacta de LangGraph fijada en lock, incluidos parent configs, pending writes, subgraphs, serializers y borrado. No publicar checkpoints intermedios como canónicos. Acotar memoria y limpiar staging abandonado.
4. Publicación corta: adquirir lock transaccional, verificar generación/lease y versión de estado/handoff, aplicar memoria, checkpoint completo (incluidas escrituras pendientes), trazas, inbox y outbox en una transacción. Si cambió estado humano o propiedad, no publicar respuesta obsoleta. No reenviar efectos externos; usar ledger durable y conciliación existente.
5. Tras commit, despachar outbox como hoy. Si commit es ambiguo, consultar evidencia durable antes de reintentar. Fallos y cancelación no deben invalidar un claim posterior.
6. Mantener modo legado hasta demostrar equivalencia; no activar autocommit en saver canónico. Revisar privacidad del staging y borrado de memoria, incluido no resucitar datos olvidados.

## Implementación y aceptación
- Primero pruebas RED de publicación obsoleta, rollback checkpoint/inbox/outbox, llegada de mensajes durante turno, handoff concurrente y ausencia de transacción abierta durante I/O simulado (inspección desde otra conexión).
- Migración aditiva de fencing, pruebas de dos conexiones y expiración; integrar claim/failure/publish conjuntamente.
- Prototipo de saver staging con versión real de LangGraph y pruebas de round-trip, subgraphs, memoria, guardrails, forget y fallo durante publicación. Elegir mecanismo solo tras validar equivalencia.
- Refactorizar dispatcher y turn_service por etapas, preservar contratos de simulador/webhook y claves históricas ARM. Revisar RAG y medios.
- CI completa y pruebas PostgreSQL ordinarias aisladas. No iniciar caos hasta demostrar invariantes y actualizar plan. No usar DB habitual, mergear ni desplegar.

## Riesgos
El ledger externo ya confirma antes de I/O; este ADR aborda la transacción histórica del turno. Una operación externa puede haber ocurrido aunque se descarte un turno; conservar evidencia y fencing de operaciones equivalentes. No prometer exactamente una vez para proveedores sin garantía. No se ha validado aún el mecanismo de staging ni implementado la migración.
