# ADR-001 — NOVA independiente e integraciones opcionales

- Fecha: 2026-12-16
- Estado: decisión de dirección arquitectónica aprobada; implementación pendiente.
- Repositorios: Agente y ARM (separados).
- Referencias auditadas: Agente `51cf8d87756af52aebf4d22308fdf85063c55439`, ARM `4baa5aaf6b50b82e8c63d217b75a104cda0c5906`.

## Contexto

NOVA es una plataforma de agentes de IA para empresas y ARM su primera integración comercial oficial, no una dependencia obligatoria. La separación física existe; la independencia funcional aún no. El plan previo de ARM ya contemplaba otros sistemas de gestión. Se revisaron estáticamente 103 archivos Python de Agente y contratos de ambos repositorios. No se ejecutó código en esta auditoría.

Hallazgos:
- `src/nova/arm/client.py` contiene `OrderSystem(Protocol)` y `ArmOrderSystem`; el grafo acepta un backend opcional. Los tipos del puerto aún provienen del esquema ARM.
- `main.py` exige ARM_API_KEY y ARM_EVENTS_SECRET fuera de desarrollo y monta el router de eventos ARM siempre.
- `turn_service.py` resuelve el cliente por tenant, `supervisor.py` usa caminos diferentes con/sin ARM, y `specialists.py` puede recurrir a modelo libre cuando falta backend. No confundir ese fallback con standalone seguro.
- Los campos de estado, verificador de montos, herramientas, errores, caché, identidad y eventos aún incluyen semántica ARM (por ejemplo precio_bs, arm_calls, authorized_amounts_bs). 19 módulos fuera de nova.arm tienen imports directos del cliente/esquemas/herramientas ARM; también hay dependencias indirectas.
- ModelGateway y ChannelAdapter ya existen. Identidad de canal todavía exige teléfono/BSUID. Memory/inbox/outbox/guardrails son activos reutilizables. El enum de canales no prueba que todos los canales funcionen.
- Migración 009 retiró las tablas comerciales locales: no restaurarlas para construir otro ERP.
- contracts/arm-api-v1.schema.json y packages/contrato/dist/api-v1.schema.json coinciden estructuralmente, versión 1.0.0, 12 operaciones; no equivale a pruebas end-to-end.
- Handoff: base.py retorna éxito si no hay ARM/identidad; specialists.py puede anunciar conexión humana no verificada. Cubrir en Agente #10.

## Decisión

Adoptar puertos y adaptadores de manera incremental. Conservar `OrderSystem` como punto inicial de extensión, no duplicarlo ni reescribir el grafo. El núcleo posee conversación, memoria, conocimiento, configuración, identidad interna, inbox/outbox, seguridad, permisos, trazas y orquestación. Capacidades opcionales de dominio consumen contratos neutrales; cada adaptador traduce sus DTO, errores y eventos. El backend comercial conectado conserva autoridad sobre catálogo, precios, stock, pedidos, pagos y devoluciones. NOVA nunca aprueba pagos ni reembolsa.

```mermaid
flowchart TD
    Canales --> Core[NOVA Core]
    Core --> Cap[Capacidades autorizadas por tenant]
    Cap --> ARM[Adaptador ARM]
    Cap --> Other[Otro backend]
    Cap --> Knowledge[Conocimiento local]
```

Perfiles objetivo:
- Standalone informativo: sin ARM ni sus credenciales; conocimiento verificable, conversación y memoria. Sin backend comercial no se crean pedidos ni se prometen precios, disponibilidad o pagos. Handoff solo se confirma si existe un destino real. No equivale a funcionar sin PostgreSQL/modelo/canal.
- Integrado: solo capacidades del backend configurado; fallo del backend implica degradación segura sin inventar datos ni saltar a otro negocio.
- Mixto: tenants independientes, unos integrados y otros standalone. Selección desde configuración e identidad confiables, nunca instrucciones del modelo.

Implementar por necesidad, con Money decimal + moneda, cantidades/unidades, ID de producto/variante, quote y versión, hechos con procedencia. Contexto de operación: tenant autorizado, cliente, identidad externa, ID de mensaje y operación/idempotencia estables; preservar semántica de las claves actuales. Permisos como intersección de capacidades, tenant, especialista, autorización, degradación y consentimiento. Distinguir no disponible, no soportado y prohibido; denegar por defecto. No hacer los secretos opcionales para integraciones habilitadas.

Separar estado local, entrega de handoff y toma de operador. Firmar y deduplicar eventos por integración. Versionar/migrar estado conservando memoria y descartando referencias comerciales de backend/identidad anteriores. Mantener contrato ARM v1 mediante mapper. No duplicar stock/contabilidad ni relajar verificaciones. No forzar monorepo o Project compartido.

## Consecuencias y alternativas

Reutilizamos cliente ARM, memoria, gateway y pruebas. Habrá trabajo adicional de contratos, migración, identidad y pruebas. Descartamos clonar un ERP, quitar globalmente requisitos de secretos, reescribir todo o desarrollar otro ERP completo para probar la frontera. El alcance standalone informativo no crea un backend comercial propio; si se requiere venta sin ERP, deberá aprobarse como decisión separada.

## Plan y verificación

S1: preservar línea base y cerrar criterios pendientes; no cambiar runtime durante medición. S2: invariantes P0 y regresión del guardrail (Agente #12), propiedad e idempotencia (ARM #3/#4), worker (Agente #9), quote/comprobantes (ARM #5/#6), handoff/hechos (Agente #10/#11), vulnerabilidades (ARM #2). Adendas existentes, no refactor amplio ni duplicación de Issues.
S3 propuesto: extracción incremental de puertos, composición/config por tenant, adaptador ARM, perfil standalone, migración estado/identidad/eventos, fake neutral y matriz E2E. S4 propuesto: inteligencia/extensibilidad, segundo adaptador real según necesidad. S5 propuesto: plataforma empresarial. No se autorizan todavía implementación ni nuevos Issues de S3.

Criterios de independencia:
- [ ] Production standalone arranca sin ARM apagado/credenciales; no intenta conectarse; auth de integraciones habilitadas sigue vigente.
- [ ] Integrado sin clave requerida falla seguro; dos tenants simultáneos no comparten credenciales, hechos, caché, identidad o permisos.
- [ ] Standalone responde con conocimiento autorizado, abstención sin fuente; rechaza capacidades no instaladas sin inventar o escribir.
- [ ] Handoff sin destino no promete entrega; con destino se prueba estado/entrega/toma.
- [ ] Nuevo adaptador de prueba neutral sin DTO ARM; composición común, sin imports ARM en módulos core nuevos.
- [ ] ARM sandbox respeta contrato y pruebas de propiedad, idempotencia, quote, comprobantes, eventos y guardrail.
- [ ] Moneda y unidades verificables, compatibilidad de checkpoints y migraciones sin repetición de efectos.
- [ ] Professional-v1 integrado comparable con baseline; suite standalone y pruebas de escritura/caos separadas. No mezclar porcentajes.

Referencias: [plan anterior ARM](https://github.com/larzekao9/ARM/blob/4baa5aa/docs/plan-arquitectura-arm-nova.md), [protocolo](https://github.com/larzekao9/Agente/blob/51cf8d8/src/nova/arm/client.py#L204-L326), [arranque](https://github.com/larzekao9/Agente/blob/51cf8d8/src/nova/main.py#L48-L71), [grafо](https://github.com/larzekao9/Agente/blob/51cf8d8/src/nova/orchestration/graph.py#L52-L89), [estado](https://github.com/larzekao9/Agente/blob/51cf8d8/src/nova/orchestration/state.py), [migración 009](https://github.com/larzekao9/Agente/blob/51cf8d8/migrations/versions/009_retire_local_commerce.py).
