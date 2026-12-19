# NOVA V2 — Operación protegida y revisión manual

Alcance: rama de desarrollo, no autorización de despliegue. No usar bases habituales
para validar ni habilitar un replay como medida de emergencia.

## Configuración y límites de confianza

- `ARM_ENABLED=true` conserva el comportamiento integrado y exige, fuera de desarrollo,
  credenciales de canal, ARM y eventos, así como llaves de operación.
  `ARM_ENABLED=false` deshabilita escrituras/lecturas ARM, eventos y su simulador;
  conserva atención informativa con RAG de política autorizado o abstención.
- `OPERATION_KEYS` es un objeto JSON secreto de ID de clave a 64 caracteres hex (32 bytes).
  `OPERATION_ACTIVE_KEY` identifica el emisor vigente. Inyectar por gestor de secretos o
  entorno seguro; nunca en Git, DB, capturas o logs. Para rotar, añadir nueva clave,
  cambiar activa, comprobar lectura con ambas versiones en un sandbox, retener las
  antiguas mientras existan solicitudes/resultados que dependen de ellas. No eliminar
  la clave si una operación sigue pendiente de conciliación.
- El proceso Python confiable debe verificar consentimiento y propiedad de recurso del
  dominio **antes** de emitir el grant persistido. No exponer grant, ledger, adaptador
  sin protección o replay al modelo, webhook público ni panel sin autorización.
  El registro de adaptadores debe estar acotado a tenant/integración y credenciales del
  mismo tenant. Reservas demuestra el contrato, no constituye un servicio comercial.
  El cliente ARM de transporte sin protección es para scripts explícitos; nunca runtime.
- AES-GCM autentica contexto y cifra request/result; los IDs, estado, hash, clave externa
  y metadatos del grant no están cifrados. Usar referencias de evidencia opacas sin PII;
  no introducir recibos, mensajes, tokens o datos financieros en esos campos.
  Aislamiento por aplicación, no RLS. Limitar el rol PostgreSQL a procesos autorizados,
  restringir conexiones y respaldos; compromiso del rol/host queda fuera de esa garantía.

## Diagnóstico de una operación

1. Operador autorizado debe identificar tenant, integración y operación en la alerta
   `inbox_failed` o `external_operation_manual_review`. Si hay incertidumbre, suspender
   nuevos intentos de esa acción y evitar responder como si se hubiera completado.
2. Consultar únicamente los metadatos mediante una sesión de solo lectura, con
   parámetros enlazados desde una herramienta interna autorizada:

   ```sql
   SELECT status, version, attempts, lease_until, updated_at, result_ref
   FROM external_operations
   WHERE tenant_id = :tenant AND integration_id = :integration
     AND operation_id = :operation;
   ```

   El hash no sustituye la evidencia del sistema externo. No volcar registros completos,
   ciphertext, payloads ni claves en registros públicos.
3. `executing` y `reconciling` tienen lease; no interferir con propietario activo.
   El gateway bloquea claims nuevos equivalentes del mismo cliente mientras exista
   una acción no terminal. ARM agrupa pedido/cotización; los demás adaptadores
   bloquean por tipo, nunca por una clave nueva. La consulta o recuperación del
   resultado existente no se bloquea.
   Un lease vencido pasa a `unknown`, nunca autoriza una nueva escritura. El worker
   trabaja lotes seriales por tenant/integración cada 10 s (más duración del lote);
   llama fuera de la transacción del ledger, con timeout menor al lease. La cota
   predeterminada es 5 intentos totales de claim (envío original incluido); un
   lookup inconcluso o falta de capacidades pasa a revisión manual. Un error de
   lookup puede mantener unknown hasta el siguiente barrido/cota.
4. ARM no anuncia lookup ni replay general. Consultar el sistema externo por un operador
   autorizado, cotejando cliente, recurso, efecto e identidad histórica; no usar un
   nuevo idempotency key. Para reservas el lookup devuelve la respuesta original
   únicamente para tenant/key coincidentes; no se activa replay.
5. Si no se puede demostrar resultado definitivo, conservar `manual_review`, informar
   incertidumbre y escalar. Si existe evidencia verificable, registrar la referencia
   en el procedimiento de soporte aprobado. No marcar terminal manualmente por SQL:
   aún no hay flujo de cierre manual autorizado con auditoría de doble control y
   persistencia cifrada del resultado. No liberar handoff ni confirmar una compra
   únicamente porque arm/booking respondieron HTTP 200 en otra operación.
6. Escalar falta de alertas, crecimiento de unknown/manual_review, claves retiradas,
   inaccesibilidad de DB o pérdida de trazabilidad. La alerta de manual_review se
   confirma con la transición; si falla, el estado no se confirma. Revisar también
   los logs de fallo de lote (clase de error, no texto/payload).

## Retención y privacidad

Mantener grants, mensajes fuente, ledger, solicitudes y respuestas protegidas y
claves de lectura de manera coherente. Las FK impiden eliminar indebidamente
fuentes aún referenciadas; no implementar borrado masivo a espaldas del dueño
de datos. No existe SLA de retención aprobado para este ledger ni procedimiento
de erasure coordinado con el sistema externo. Definir ventana mínima según
reconciliación, plazo de reclamos, política de privacidad y obligaciones aplicables;
probar exportación, revocación y purga autorizadas en un sandbox antes de producción.
Los datos y logs anteriores a V2 no quedan automáticamente cifrados por este cambio.

## Runtime por etapas y checkpoints provisionales (ADR-004)

- `STAGED_TURN_RUNTIME=true` (valor por defecto) activa la publicación atómica por etapas:
  claim corto → preparación corta → descarga/transcripción/embeddings/RAG/ARM/LLM/LangGraph
  sobre `thread_id` provisional `nova-stage-<hex>` → publicación atómica corta (checkpoint,
  memoria, traza, handoff, media, outbox e inbox) → despacho posterior.
- `STAGED_TURN_RUNTIME=false` revierte explícitamente al camino legado de una sola
  transacción. No activar autocommit sobre threads canónicos.
- Antes de aceptar escrituras provisionales, `ensure_checkpoint_schema()` ejecuta
  `checkpointer.setup()` e instala los triggers `nova_stage_write_guard` (migraciones 023–025)
  una sola vez por proceso bajo advisory lock. Si falta la migración 023, falla cerrado.
- Cada stage registra `privacy_version`. El trigger de escritura y la publicación
  comprueban que siga coincidiendo con la versión actual del cliente; una versión obsoleta
  no puede guardar o publicar checkpoints.
- El orden de bloqueo es fence advisory de privacidad `(tenant, customer)` → lock de turno
  de conversación → filas de conversación/inbox → registro y filas de checkpoint. Los
  borrados multiconversación recorren IDs en orden ascendente. No añadir una ruta que tome
  primero un lock de conversación y luego solicite el fence de privacidad.
- Limpieza de stages abandonados: el worker continuo (`run_inbox_worker`) invoca
  `cleanup_abandoned_stages(settings)` de forma idempotente, acotada y multitenant. Solo
  elimina stages cuya generación quedó reemplazada (`generation < turn_generation`) o sin
  lease vigente (`lease_expires_at <= clock_timestamp()`). Nunca elimina un stage activo solo
  por antigüedad.
- Inspección de solo lectura de stages (sin volcar contenido de checkpoints):

  ```sql
  SELECT s.tenant_id, s.conversation_id, s.generation, c.turn_generation, s.created_at
  FROM turn_checkpoint_stages s
  JOIN conversations c ON c.id = s.conversation_id AND c.tenant_id = s.tenant_id
  ORDER BY s.created_at ASC
  LIMIT 50;
  ```

- Privacidad: `forget_customer()` incrementa `customers.privacy_version`, borra memoria,
  resúmenes, vectores, temas y ejecuta `erase_customer_checkpoints()` (canónicos y stages).
  Los indexadores detached comparan la versión antes de insertar, y Stage 4 la valida antes
  de publicar respuesta/memoria/checkpoint. `forgotten_before` se conserva además como
  límite temporal para lecturas de historial.

## Medios provisionales

- Los objetos descargados se registran en `provisional_media_files` con tenant, backend,
  clave, antigüedad y lease. Al confirmar la fila durable `media_files`, el marcador se
  elimina dentro de la misma transacción.
- `cleanup_provisional_media()` solo cuenta candidatos antiguos, con lease vencido y sin
  referencia durable. `dry_run=False` falla explícitamente: no existe política de
  retención aprobada ni borrado físico automatizado. La ventana entre guardar un objeto y
  registrar su marcador sigue siendo residual.

## Riesgos pendientes del diseño

- Aislamiento por aplicación, no RLS: compromiso del rol PostgreSQL queda fuera de esta
  garantía.
- No existe todavía SLA de retención aprobado para el ledger externo ni flujo de cierre
  manual auditado con doble control.
- `orjson 3.13.0` mantiene 4 CVE upstream sin versión corregida reportada por `uv audit`.
- ARM, auditado sin cambios en `48b71b1b5910005165e9cc974bbccfe2855ae84e`, conserva siete
  findings de producción agregados en la cadena de `exceljs`; npm propone un downgrade
  major y no se aplicó.
- Archivos multimedia descargados a almacenamiento antes de un fallo de publicación pueden
  quedar sin fila en `media_files` hasta que exista un GC de almacenamiento separado.
- Las pruebas definitivas de caos permanecen pendientes de auditoría independiente (workflow
  manual `.github/workflows/chaos.yml`, no ejecutado). GitHub solo permite dispatch cuando
  el workflow existe en la rama predeterminada; esta rama no modifica `main`.
