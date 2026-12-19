# NOVA V2 — Plan de continuidad y entrega

Fecha: 2026-12-17. Rama: `feat/nova-v2-provider`.
Base auditada para este traspaso: `e62d1fb70c8a0fcac302f143228c602af4884739`.
CI de esa base: ejecución 50211884181, success (consultada en GitHub).
PR: https://github.com/larzekao9/Agente/pull/1. Seguimiento: Agente #9 y épica #3; ARM #4, #5, #6.

## Mandato y límites

NOVA debe ser un agente universal de atención y ventas por WhatsApp, integrable con sistemas de cualquier nicho. ARM es el primer adaptador, no una dependencia obligatoria del núcleo. Priorizar integración sobre nuevas abstracciones. Completar implementación y pruebas funcionales ordinarias antes de ejecutar caos. Trabajar en la rama indicada, commits coherentes por bloque, CI verde antes de avanzar. No mergear main, desplegar, modificar bases habituales, usar credenciales reales en pruebas ni cerrar issues sin evidencia. El usuario prefiere una verificación local consolidada al final, no comandos manuales por cada commit.

## Inventario real (no confundir código con activación)

- contracts.py: identidad tenant/integration/action/type, hash, estados y capacidades conservadoras.
- repository.py y migración 018: registro durable, CAS por versión y lease, expiración a unknown; no RLS ni autorización efectiva.
- request_store.py y migración 019: bytes sellados, FK compuesta, verificación hash; contexto ligado a identidad.
- protection.py (93be99b): AES-256-GCM, nonce aleatorio, claves versionadas inyectadas. Dependencia separada requirements-operation-protection.txt, CI instala al final. Falta consolidar pyproject/uv.lock y configuración real; revisar versión y vulnerabilidades. No plaintext fallback.
- executor.py (cad2445): execute_protected guarda original antes de claim/dispatch, vincula bytes y clave. Caller debe autorizar. Falta integración real y pruebas específicas. Revisar persistencia de evidencia, resultados existentes, límites temporales y fallos de commit.
- reconciliation.py, worker.py, replay.py (c4008ac): lookup preferido, replay opt-in si no hay lookup y garantía durable, hash y bytes originales. Lookup inconcluso -> revisión manual. Garantía de replay depende del adaptador. Revisar duplicación de contratos y errores de persistencia.
- service.py (d61a2d0, fix 7700849): bucle periódico serial; main.py (f3d9021) acepta recovery_batches explícitos, vacío por defecto. No hay registro productivo.
- gateway.py (e62d1fb): registro por tenant/integration y callback authorize; no autorización persistida conectada. booking_adapter.py: HTTP POST /reservations y GET /reservations/by-key, verifica tenant/key; no servidor de referencia ni prueba HTTP aún. No afirmar segundo adaptador funcional hasta probarlo.
- Tests actuales: contratos, repositorio, executor, recovery policy, protección y gateway. Mocks no prueban concurrencia real ni aislamiento completo.

## Orden de ejecución y aceptación

### A. Seguridad efectiva (P0)
- [x] Consolidar dependencia criptográfica y lock mediante uv lock real; CI frozen, sin saltar pruebas de cifrado. Commit `af38249`, CI [50213797670](https://github.com/larzekao9/Agente/actions/runs/50213797670) success.
- [x] Configurar claves externas a DB con SecretStr o mecanismo equivalente; validar formato/longitud, clave activa, claves antiguas para lectura; nunca registrar secretos. Rotación manual documentada suficiente.
- [x] Resolver autorización desde acción persistida y confirmación real, ligada a tenant, integración, cliente, tipo y hash; nunca aceptar identidad inventada por LLM. Vincular clave externa estable a esa autorización.
- [x] Probar rechazo de acceso cruzado, manipulación, clave incorrecta, ausencia de configuración, payload diferente y rollback previo al envío. Evaluar RLS según modelo de amenazas; no afirmar aislamiento DB si solo hay filtros.
- Aceptación: ningún dispatch no autorizado; solicitud protegida durable antes de I/O; sin secretos ni datos sensibles en logs.

### B. NOVA + ARM real (P0)
- [x] Auditar HEAD de ambos repos y rutas de escritura antes de editar. Revisar src/nova/arm/client.py, execution/arm_tools.py, channel/inbox_state.py, orchestration/turn_service.py, config.py, main.py.
- [x] ARM conserva claves históricas derive_idempotency_key(kapso_message_id,step); no sustituir por nova:v1 en operaciones existentes. Confirmar garantías por endpoint y códigos 409 activo vs legado requiereReconciliacion, 422 conflicto, 429/5xx, timeout, respuesta inválida. No declarar lookup/replay soportado sin contrato real.
- [x] Integrar gateway/execute_protected en escrituras autorizadas (pedido, cotización, confirmación, comprobante, cancelación, devolución, entrega, envío/pago, handoff según contratos reales). Mantener resultados tipados y evidencia recuperable; no perder respuesta comercial al devolver solo OperationRecord.
- [x] Propagar OperationOutcomeUnknown hasta inbox; no convertirlo en fallback normal ni retry ciego. No afirmar éxito ni crear nueva clave ante incertidumbre. Escalar a humano/revisión si no hay garantía. Preservar checkpoints y transacciones cortas sin I/O externo dentro. (Implementado y validado con ADR-004 en runtime por etapas `STAGED_TURN_RUNTIME=true`; pendiente verificación CI remota y auditoría independiente previa a caos. Ver `docs/NOVA-V2-IMPLEMENTATION-HANDOFF.md`.)
- [x] Registrar recovery_batches por tenant/integración con credenciales autorizadas y ciclo de vida; timeouts acotados, cancelación, errores aislados, observabilidad básica sin payload. Revisar leases vs timeout y backoff para evitar bucles.
- [x] Probar integración HTTP real ARM en sandbox aislado: éxito, rechazo, repetición, respuesta perdida, autorización cliente/tenant, cotización versionada, comprobante ambiguo, handoff.
- Aceptación: mismo efecto comercial que antes, sin duplicados ni confirmaciones falsas, evidencia durable y recuperación conservadora.

### C. Segundo adaptador e independencia (P0 para demostrar arquitectura)
- [x] Implementar servicio de referencia de reservas controlado (fixture HTTP con persistencia e idempotencia demostrables si se anuncia esa capacidad); no construir producto comercial completo.
- [x] Probar BookingHTTPAdapter mediante HTTP real de prueba o ASGI transport, gateway, persistencia, lookup, rechazo de tenant/key incorrectos, respuesta perdida. No habilitar replay si servicio no garantiza atomicidad.
- [x] Hacer ARM opcional por configuración explícita, preservando defaults compatibles y seguridad de rutas ARM cuando activas. Revisar missing_secrets, router, dependencias de orquestación; modo standalone informativo sin ARM y sin credenciales ARM obligatorias.
- Aceptación: mismo núcleo ejecuta ARM y reservas; arranque standalone; reglas de nicho fuera del núcleo. Sin credenciales reales.

### D. Validación ordinaria previa a caos
- [x] Pruebas unitarias e integradas de todos los caminos nuevos, incluidas dos conexiones PostgreSQL para CAS y aislamiento; usar base CI o sandbox desechable.
- [x] Revisar evidencia terminal, recuperación de resultados, límites de reintento, alertas de manual_review/unknown, privacidad y retención. Documentar operación y recuperación manual.
- [x] CI completa: ruff check, ruff format --check, mypy, alembic upgrade head, pytest no integration, benchmark offline, guardrail PG, eval gate y cifrado real. Ejecutar integración explícita aparte si marcada integration.
- [x] No iniciar caos hasta que A–D estén aprobados y documentados. Reportar bloqueos reales.

### E. Caos y cierre (solo después de A–D)
- [ ] Crear sandbox nuevo con provisioner vigente; revisar manifest, perfil, commits, puertos y run.lock/consumed.json. No reutilizar sandbox consumido ni tocar DB normal. Leer scripts actuales antes de ejecutar.
- [ ] Caos real coordinado NOVA/ARM: caída antes/después de commit, respuesta perdida, reinicio, dos workers, lease expirado, fallo DB, timeout, duplicados, aislamiento tenant/cliente, no aprobación automática de pago. Probar segundo adaptador y standalone.
- [ ] Benchmark comparable a S1: corpus professional-v1 61 turnos x2, baseline 122, cobertura y métricas semánticas/fallbacks/latencia, revisión humana de alertas. Baseline semántica reportada 78.60%; objetivo >=85% es propuesta, no criterio aprobado. Cero duplicados, accesos cruzados y confirmaciones falsas en escenarios probados.
- [ ] Revisar pendientes de Sprint 2: complemento_pintura, HUMAN_ONLY, piloto cotización estricta, vulnerabilidades ARM, issues abiertos. No cerrar épica por CI verde únicamente.
- [ ] Entregar evidencia, SHA, resultados, riesgos residuales y comandos locales consolidados. No merge/deploy sin aprobación.

## Fuera de alcance inmediato

KMS/Vault obligatorio, rotación automática, SDK público, dashboard avanzado, plataforma empresarial de configuración, segundo negocio real. Propuesta de sprints posteriores: S3 desacoplamiento completo, S4 multidominio, S5 plataforma, S6 optimización/despliegue. No expandir alcance sin acuerdo.

## Entorno y seguridad de pruebas

Windows local con PostgreSQL 16/pgvector en 5433; rutas han variado (D:/Agente, D:/ARM o C:/Proyectos/Agente y Arm): verificar, no asumir. DB habituales nova, nova_whatsapp y nova_whatsapp_test no son sandboxes de caos. Provisioner scripts/benchmark_sandbox.py y scripts/chaos_inbox.py: revisar versión vigente. Nunca compartir connections.json, .env, tokens ni logs privados. Router de modelos externo con clave local; no pedir que se pegue en chat. Kapso simulado para pruebas. CI usa PostgreSQL desechable. ARM #4 documenta idempotencia transaccional y claves legadas ambiguas: no borrar/reutilizar. 

## Protocolo para el agente sucesor

1. Leer este plan, ADR-001/002/003, HEAD y diff actual, issues y CI. No confiar en porcentajes previos ni asumir que este documento sigue actualizado.
2. Ejecutar A–D en orden de dependencias, agrupando cambios coherentes. Actualizar casillas solo con evidencia (SHA, test, run ID). Si CI falla, leer logs y corregir sin deshabilitar checks.
3. Si falta un contrato, credencial, servicio o permiso, declarar bloqueo; no inventar garantía ni simular éxito. Continuar trabajo independiente seguro.
4. Mantener informe de progreso en este archivo. No prometer trabajo en segundo plano. Entregar al usuario un estado consolidado antes de caos.


## Progreso de continuación — 2026-12-17

- Auditoría inicial: Agente HEAD `ec5f6c53e1a79880a2adc1624d80348aed566410` (solo añade este plan sobre `e62d1fb`), PR #1 draft, [CI 50212297733](https://github.com/larzekao9/Agente/actions/runs/50212297733) success. Fallos históricos 50211115523 y 50211274526 corregidos en 7700849; ejecución 50211486107 success. Leídos los ADR 001–003. Agente #3, #9, #10, #11 y #5 siguen abiertos; ARM #4 cerrado, #5, #6 y #2 abiertos. ARM rama feat/arm-v2-provider y sprint2/arm-integracion en `48b71b1b5910005165e9cc974bbccfe2855ae84e`. No se cierran issues.
- A1: `uv add 'cryptography>=46.0.7' --no-sync` resolvió el lock real a 51.0.1; `uv sync --frozen` instaló el paquete. Eliminada la dependencia separada 46.0.4, afectada por [CVE-2026-26007](https://github.com/advisories/GHSA-r6ph-v2qm-q3c2) (no afecta directamente al uso AES-GCM, pero se evita la versión vulnerable). [Otra corrección en 46.0.7](https://github.com/advisories/GHSA-p423-j2cm-9vmq). Esto no certifica ausencia de otras CVE.
- A2 parcial: `OPERATION_KEYS` (SecretStr, objeto JSON de ID alfanumérico a 64 caracteres hex) y `OPERATION_ACTIVE_KEY` (SecretStr, ID activo). Inyectar desde gestor de secretos/entorno, nunca Git o DB. Para rotar: añadir nueva clave, cambiar ID activo y conservar claves antiguas hasta concluir la retención de sus registros. No retirar claves de acciones pendientes. El constructor configurado falla cerrado, sin eco del material. Falta conectarlo al runtime y resolver autorizaciones.
- Verificación local A1/A2: ruff check OK; ruff format --check 205 archivos OK; mypy 125 archivos OK; pytest tests/test_operation_protection.py 9 passed (cifrado real obligatorio, rotación, manipulación y configuración inválida). CI [50213797670](https://github.com/larzekao9/Agente/actions/runs/50213797670) success en `af3824932bf801b70a61399a8ee71bda2b04a724`. Sin acceso a DB local ni pruebas de caos.

- Auditoría adicional: `uv audit --locked --no-dev` no reportó vulnerabilidades de cryptography 51.0.1, sí cuatro avisos de orjson 3.13.0 sin arreglo disponible según OSV (CVE-2026-111189, CVE-2026-120506, CVE-2026-111186, CVE-2026-111182). Riesgo residual; no se habilitan datos reales.
- A3 infraestructura: migración 020 conserva grants inmutables con tenant, integración, cliente, conversación, inbox, tipo, hash y clave externa. Gateway verifica el grant persistido (ya no acepta callback booleano arbitrario); executor acota el envío y cifra la respuesta terminal en la misma transacción del CAS. El grant exige un inbox con lease válido para inserción; los joins verifican propiedad. No sustituye la comprobación de consentimiento específico: conectar políticas deterministas de ARM en B antes de afirmar seguridad efectiva. No hay RLS: el rol de aplicación puede leer metadatos de varios tenants; la autorización es de aplicación, no aislamiento frente a compromiso de ese rol. La retención debe conservar los mensajes fuente mientras haya grants; no se habilita purga destructiva.
- Pruebas nuevas: `test_operation_authorization.py` (PostgreSQL CI, aislamiento y alteración de hash/clave/cliente); `test_protected_request_commit_failure_prevents_dispatch` (rollback previo al I/O); gateway deniega sin grant. Local: ruff, formato, mypy y 14 pruebas focalizadas OK; CI [50214290838](https://github.com/larzekao9/Agente/actions/runs/50214290838) success en `07b2a968c2de959908b48242be43320a17e87136` (incluye migración 020 y prueba DB).

- B auditoría ARM: HEAD `48b71b1b5910005165e9cc974bbccfe2855ae84e`. `arm/src/models/api-arm.ts:ejecutarIdempotente` reserva, ejecuta y guarda respuesta en una transacción, con lock por tenant/operación/clave. `arm/src/controllers/api-arm.ts` distingue 409 activo vs histórico `requiereReconciliacion`, 422 conflicto de parámetros, tasa y errores. No hay lookup público verificado; NOVA no habilita replay, tampoco ante 409 activo. Se conservan claves por ID de Kapso + paso, incluidas reemisión de cotización y handoff de fallo.
- B implementación: `build_default_arm` y simulador crean el cliente con escrituras protegidas; el contexto procede del inbox y cliente persistidos, fuera del estado del LLM. Se exige confirmación positiva real para pedido/cotización/cancelación; las demás escrituras conservan las reglas deterministas de flujo y recurso de cliente. El cliente recupera respuesta tipada o rechazo cifrado; incertidumbre (409 de idempotencia, conflicto de clave, 429/5xx, timeout, contrato inválido) se propaga al inbox para revisión, no fallback de escritura. La clave global queda limitada al tenant por defecto. El aviso de fallo humano usa el inbox fallido y el estado handoff persistido, sin mantener su conexión durante el HTTP. Los clientes de transporte explícitos de scripts/pruebas se distinguen del runtime protegido.
- B recuperación: lotes para tenants con credenciales configuradas desde lifespan, settings de base explícitos, timeout menor al lease, límite de intentos para lookup, logs y alerta operacional al pasar a revisión manual. ARM no anuncia lookup ni replay. No sustituye la conciliación autorizada ni supone que todo efecto desconocido está resuelto.
- Verificación local B: ruff, formato, mypy; tests focalizados de confirmación, adaptador, guardas, tenant y recuperación. `test_arm_protected_operations.py` usa peer ASGI con PostgreSQL desechable; comprueba clave, autorización, cifrado antes de I/O, resultado y rechazo repetido, 409 activo/legado, 422 conflicto, 429/503 y respuesta inválida. No ejecutado localmente (sin PG desechable), pendiente CI. **No equivale a ARM real:** falta sandbox coordinado con servicio y credencial sintética, incluyendo cotización versionada, comprobante ambiguo, respuesta perdida y handoff reales. El provisioner vigente fija perfiles/árboles históricos; no usar DB normales ni consumir sandbox de caos antes de A–D.

- CI B `d109c31816a5ef267640ee56fd540e8256877d5e`: [50215165792](https://github.com/larzekao9/Agente/actions/runs/50215165792) failure; logs job 154869007232: 942 passed, 24 skipped, 24 deselected, 1 fallo en `test_every_arm_operation_belongs_to_some_list` porque lookup de recuperación era método público del cliente. Las ocho pruebas ASGI/PostgreSQL pasaron. Corrección: política de recuperación ARM separada del cliente de herramientas (no se agrega lookup a la lista blanca). Además, según controlador real, 409 `comprobante_ambiguo` y `cotizacion_cambiada` son rechazos terminales; conservar error tipado (no confundir con `idempotency_en_curso`). Nuevas regresiones: commit `077c0a2d99e2436946d0dcab367f3decff1f85d7`, [CI 50215423169](https://github.com/larzekao9/Agente/actions/runs/50215423169) success.

- B integración real ordinaria: job `arm-http-integration` separado en CI, checkout ARM fijado a `48b71b1b5910005165e9cc974bbccfe2855ae84e`, PostgreSQL desechables `nova_ci` y `arm_ci` en puertos distintos, migraciones de ambos, fixture demo y credencial estricta sintética de un tenant exclusivo. `scripts/arm_ci_http.ts` sirve por HTTP local la ruta POST y el controlador **reales** del checkout, sin construir un ERP ni activar IA de ARM; exige GITHUB_ACTIONS, conexión exacta y base vacía. `test_arm_real_operations.py` comprueba cotización versionada/rechazo anterior, repetición, acceso cliente/tenant, pérdida de respuesta tras commit y no reenvío, comprobante ambiguo/revisión, handoff y conciliación manual. No se usa el provisioner histórico ni bases del usuario. Falta verificar resultado remoto; esta suite ordinaria no sustituye caos E.


- Evidencia A/B: run [50215818615](https://github.com/larzekao9/Agente/actions/runs/50215818615) success, commit `1d092c444e3fe38daf11dd2c143485d5d29e124f`. Jobs [quality-and-tests 154871150151](https://github.com/larzekao9/Agente/actions/runs/50215818615/job/154871150151) y [arm-http-integration 154871150568](https://github.com/larzekao9/Agente/actions/runs/50215818615/job/154871150568) success, incluyendo el contrato HTTP real y las migraciones. ARM #5/#6 conservan evidencia anterior en comentarios 7823661480/7826815339, pero no se cierran. La propagación al inbox está implementada; queda revisar el alcance de la conexión del turno/checkpointer (el ledger y la conciliación sí separan I/O de sus transacciones). No presentar el puente de ruta/controlador de ARM como servidor Next completo.
- C implementación: `ARM_ENABLED=false` (default true) evita credenciales ARM obligatorias, montaje de eventos ARM, recuperación ARM, simulador específico de ARM y llamadas al adaptador incluso si se inyecta uno; conserva webhook Kapso y RAG de política por tenant, con abstención determinista si no dispone de conocimiento autorizado. No se promete operación ni éxito de handoff inexistente. Con ARM activado, requisitos previos intactos. El adaptador de reservas ahora conserva respuesta terminal cifrada en dispatch y lookup.
- C fixture de referencia: `tests/test_booking_http_operations.py`, servicio HTTP ASGI sobre SQLite temporal, transacción y clave única (tenant,key), hash de payload, identidad autenticada sintética, reinicio de la aplicación manteniendo la base y lookup autoritativo. El gateway no habilita replay aunque el fixture pueda responder a solicitudes idénticas; la prueba PostgreSQL exige pérdida de respuesta, recuperación por lookup y un único registro de reserva. No es integración comercial ni expone operaciones al LLM. Local: ruff, mypy y 7 tests de standalone/producción/fixture OK; integración PostgreSQL pendiente de CI.


- C confirmado: commit `fc893c40991f0528d515000c2de2fec1eaaae036`, [CI 50216502104](https://github.com/larzekao9/Agente/actions/runs/50216502104) success (jobs quality-and-tests y arm-http-integration). Fixture real ASGI/SQLite, PostgreSQL/gateway y lookup tras pérdida de respuesta; validación del tenant/key; standalone probado sin ARM ni secretos ARM. El fixture no se registra como producto o herramienta pública.
- D: nueva suite `test_operation_postgres_integration.py` (CAS de dos conexiones físicas, dos gateways sobre una acción, acceso cruzado, clave cifrada incorrecta, inbox unknown sin retry, transición+alerta). Corrección: la alerta de manual_review se guarda en la misma transacción que su transición, de modo que no se pierde al fallar el commit; resultado cifrado intacto. Integridad inválida del request persistido falla cerrado, con unknown en lugar de retry libre. Se añade step CI explícito para integración PostgreSQL ordinaria y regresiones de checkpoint/handoff/pgvector/memoria, sin habilitar caos E ni servicios reales. Guía `docs/NOVA-V2-OPERATIONS-RUNBOOK.md`: rotación, inspección, revisión manual, riesgos de retención y límite de RLS. Pendiente evidencia CI de D.
- Pendiente explícito B: mover I/O externo fuera de la transacción del turno/checkpoint histórica (la del ledger ya es corta). Conservar atomicidad de checkpoint/inbox/outbox es un requisito de #9; una conexión autocommit sería regresión. La reestructuración requiere diseño de publicación transaccional de checkpoints. No marcar la casilla B que agrupa este requisito ni dar luz verde a E. No existe todavía política de retención del ledger aprobada ni cierre manual con auditoría, documentados como riesgos de producción, no como funcionalidades implementadas.


- D verificado en `d9b72deef5bc2adb704cf536b240c50e919f1149`, [CI 50217068750](https://github.com/larzekao9/Agente/actions/runs/50217068750) success. Job [quality-and-tests 154875315066](https://github.com/larzekao9/Agente/actions/runs/50217068750/job/154875315066): 951 passed, 24 skipped, 28 deselected en suite no integration; las tres nuevas pruebas PG y siete regresiones ordinarias pasaron (10 passed, 2 deselected); guardrail PG 1 passed; eval gate 74 passed; benchmark offline y cifrado obligatorio success. Job [ARM real 154875315277](https://github.com/larzekao9/Agente/actions/runs/50217068750/job/154875315277) success. No se habilitó caos real, ni modelos externos, ni credenciales reales.
- Refuerzo posterior: además de no reenviar la misma clave, el gateway serializa únicamente el claim PostgreSQL por tenant/integración/cliente con advisory xact lock y verifica ausencia de otra operación equivalente preparada, en ejecución, incierta o en manual_review. Se conserva lectura del resultado de la identidad existente. Default: mismo tipo; ARM agrupa creación de pedido, emisión y confirmación de cotización. Una nueva confirmación del mismo cliente no puede saltar la incertidumbre con una clave distinta. Handoff y otras acciones no equivalentes siguen disponibles. Pruebas agregadas en booking (nuevo inbox persistido) y ARM real (nueva compra). Requiere CI nueva; el bloqueo es deliberadamente conservador y no autoriza cierre manual.

## Estado consolidado previo a caos (2026-12-17)

- Refuerzo de fencing confirmado: `99ae64b026064768e9d3dbcba6729b74f9190b2c`, [CI 50217511984](https://github.com/larzekao9/Agente/actions/runs/50217511984) success. [Job 154876803870](https://github.com/larzekao9/Agente/actions/runs/50217511984/job/154876803870): 951 passed, 24 skipped, 28 deselected; integración ordinaria 10 passed, 2 deselected; benchmark offline 59 passed + 18 subtests; guardrail PG 1 passed; eval gate 74 passed; cifrado 9 passed; lint/formato/mypy y migraciones success. [Job ARM 154876804178](https://github.com/larzekao9/Agente/actions/runs/50217511984/job/154876804178): 1 passed, contrato HTTP con ARM fijado. Ambos prueban bloqueo de nueva acción equivalente frente a resultado incierto, aparte de la repetición de la misma identidad.
- A: implementado y probado en alcance del ledger/gateway (no RLS, sin proclamar aislamiento ante compromiso del rol DB).
- B: integración y recuperación ARM real verificadas; **pendiente requisito transversal de separar I/O de la transacción histórica del turno/checkpoint**, no del ledger. El código conserva atomicidad de estado, memoria, inbox y outbox. No declarar B cerrado ni E autorizado. La siguiente tarea es diseñar y validar publicación atómica de checkpoints y efectos locales en etapas, manteniendo exclusión de turnos y recuperación, sin sustituir por un checkpointer autocommit inseguro.
- C: implementado y probado (fixture de referencia HTTP/SQLite; servicio de reservas comercial no construido; ARM explícitamente opcional).
- D: validación ordinaria de lo implementado y documentación operativa completadas; no equivale a certificar el requisito pendiente de B ni autorizar E. Los tests legacy que requieren modelos/servicios externos no configurados se dejaron fuera; las pruebas marcadas integration elegidas usan CI desechable, y el ARM real tiene job separado. No se ejecutó el provisioner de caos.
- Riesgos pendientes de producción: RLS/roles y acceso privilegiado; política de retención y borrado coordinada, resolución manual auditada de operaciones inciertas; avisos de orjson sin arreglo reportado por auditoría; no se certificó stack completo de ARM/Next ni benchmark semántico profesional-v1. Los clientes ARM sin protección de scripts explícitos no deben usarse en runtime.
- Restricciones verificadas: cambios solo en la rama `feat/nova-v2-provider`; no merge, no despliegue, no modificación de bases habituales, no cierre de issues y no activación de caos E. PR #1 permanece para revisión.

### Verificación local segura (opcional, consolidada)

En checkout de la rama indicada, tras verificar el SHA y el entorno: `uv sync --frozen`,
`uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src`,
`uv run pytest tests/test_operation_protection.py tests/test_operation_contracts.py tests/test_operation_executor.py tests/test_operation_gateway.py tests/test_operation_recovery.py tests/test_standalone.py -q`.
No ejecutar migraciones o la suite PG completa apuntando a las bases habituales. Los tests
persistentes requieren una base nueva y desechable explícita; CI realiza esas validaciones.
Las validaciones PostgreSQL de la remediación AUD requieren una nueva corrida tras el push.

## Seguimiento AUD-01 a AUD-08 — 2026-12-19

- Implementación local en `feat/nova-v2-provider` basada en
  `eea510d0647c307e8295a93b5de78afd60678d50`. Fence monotónico `privacy_version`,
  constraints compuestas tenant-cliente/conversación, validación de migraciones en CI,
  tracking dry-run de medios y ampliación del workflow manual de caos.
- Verificación local: Ruff y formato OK (294 archivos), mypy OK (130), pruebas staged
  unitarias 5/5, y suite segura 917 passed, 36 skipped, 53 deselected. Casos que requieren
  PostgreSQL local en `127.0.0.1:5433` y una aserción de permisos POSIX en NTFS se
  excluyeron deliberadamente; el servicio local no se inició ni se consultó.
- `uv audit --locked`: cuatro findings en `orjson 3.13.0`, sin versiones corregidas.
  ARM se auditó en lectura en SHA `48b71b1b5910005165e9cc974bbccfe2855ae84e`; hay siete
  paquetes afectados en la cadena de `exceljs`, pero no se cambió ARM ni su lockfile.
- Estado: CI [50525650870](https://github.com/larzekao9/Agente/actions/runs/50525650870)
  pasó en `quality-and-tests` y `arm-http-integration`, incluyendo PostgreSQL/pgvector,
  migraciones y suite de concurrencia; informe completo en
  [NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md](./NOVA-V2-PRECHAOS-AUDIT-REMEDIATION.md).
  No se ejecutó caos, no se tocó `main` ni bases habituales y no se cerraron Issues/PRs.
  El workflow `workflow_dispatch` de caos no está disponible hasta que exista en la rama
  predeterminada; no se modificó esa rama para habilitarlo.
