# Plan: ofertas y descuentos en el ARM y en el agente

Objetivo: que el dueño publique ofertas en el ARM, que el ARM las aplique al cotizar y al crear
pedidos, y que el agente las informe, las aplique y sepa responder cuando el cliente pregunta por
una oferta (con texto o mandando la foto de un volante o una publicación).

Toca **dos repositorios**:

| Repo | Ruta | Qué cambia |
|---|---|---|
| ARM (TypeScript, Next.js, Drizzle) | `/Users/larzekao/Desktop/Trabajo/Agente + ARM` | Modelo de ofertas, migración, cálculo de precios, contrato v1, panel, eventos, pruebas |
| Agente (Python) | `/Users/larzekao/Desktop/Trabajo/agente-nuevo-cerebro` | Contrato sincronizado, cliente ARM, herramienta `ver_ofertas`, resumen con descuento, reglas, foto de oferta, tests |

El ARM es la única fuente de verdad. El agente nunca calcula, crea ni negocia un descuento.

---

## 1. Estado actual (verificado en el código)

**ARM**
- No existen ofertas ni promociones. Lo único parecido:
  - `productos.precio_mayoreo_desde_unidades`: solo es el umbral a partir del cual «lo decide una
    persona»; **no** cambia el precio.
  - `ventas.descuento_bs` + `motivo_descuento`: descuento manual en ventas de mostrador (D7).
- Todos los precios de un carrito salen de **una sola función**: `calcular()` en
  `arm/src/models/pedidos/crear.ts` (L44-89). La usan `cotizarCarritoDe`, `crearPedidoDe`,
  `crearPedidoManual` y `cotizaciones-carrito.ts` (`calcularCarrito`). Ese es el punto de enganche.
- `modificar.ts` (L44-45, L150): las líneas que ya estaban conservan su precio; las nuevas toman el
  vigente.
- `ventas/registro.ts::registrarVentaDePedido` (L192+): copia `precio_unitario_bs` y `subtotal_bs` de
  `pedido_items` y pone `subtotalBs = totalBs = ped.totalBs`, `descuentoBs = 0`.
- `pedidos/postventa.ts` L87: la devolución calcula el monto como
  `precioUnitarioBs * cantidad`. **Consecuencia de diseño:** `precio_unitario_bs` de una línea debe
  ser el precio **ya con la oferta**, o se devolvería más de lo cobrado.
- Reglas de módulos (`scripts/prueba-modulos.ts`): grafo `ventas → pedidos → inventario → catalogo`,
  puerta única (`index.ts`), escritor único por módulo, vistas sin BD. Hay que registrar el módulo nuevo.
- `packages/contrato/src/api-v1.ts` L107: «`cotizarCarrito` no cambia porque el agente desplegado
  rechaza campos desconocidos». Los modelos del agente tienen `extra="forbid"`.

**Agente**
- Regla en `_REGLAS` (`src/nova/agente/cerebro.py` ~L67): «No das descuentos ni rebajas ni cambias
  precios». Herramienta `pasar_a_persona` para mayoreo y descuentos.
- `herramientas.py::_lineas` arma las líneas del resumen con `p.precio_bs` del **catálogo**, no con lo
  que devuelve el ARM. Con ofertas el resumen mostraría el precio sin descuento: hay que cambiarlo.
- `SalidaCotizarCarrito` hoy solo trae subtotal, envío y total; no trae líneas.
- `_revisar` ya rechaza montos, códigos, enlaces y plazos que no salen de una herramienta.
- El clasificador de fotos (`receipt_extractor.py::clasificar_foto`) distingue
  `comprobante | producto | otro`.

---

## 2. Decisiones de diseño (obligatorias)

- **D1. La oferta es un dato, no código.** Una fila de `ofertas` con tipo, valor, alcance, vigencia y
  condiciones. Nada de `if` por promoción.
- **D2. Tipos de la v1** (solo estos cuatro):
  | Tipo | Campos | Descuento de la línea |
  |---|---|---|
  | `porcentaje` | `valor` (1-90) | `precio × cant × valor/100` |
  | `monto` | `valor` (Bs por unidad) | `min(valor, precio) × cant` |
  | `precio_especial` | `valor` (precio final por unidad) | `max(precio − valor, 0) × cant` |
  | `lleva_paga` | `lleva`, `paga` (p. ej. 3 y 2) | `floor(cant / lleva) × (lleva − paga) × precio` |
- **D3. Alcance:** `producto` (lista de productos), `categoria` (lista de categorías) o `tienda`.
- **D4. Condiciones v1:** `desde_unidades` (mínimo por línea, por defecto 1), `inicia`, `termina`
  (nullable = sin fin), `activa` (pausar sin borrar).
- **D5. Una oferta por línea, sin acumular.** Si varias aplican, gana la que da **más descuento al
  cliente**; empate → la de `id` menor. Nunca se suman dos ofertas en la misma línea.
- **D6. Vigencia** en la zona horaria del negocio (la misma que usa `ventas/reportes.ts::zonaHorariaDeNegocio`).
  `inicia` incluido, `termina` incluido hasta las 23:59:59 de ese día.
- **D7. Precio congelado.** Al crear el pedido, cada línea guarda precio de lista, descuento, oferta
  aplicada y precio final. Si la oferta vence o cambia después, el pedido no cambia.
- **D8. `precio_unitario_bs` = precio final por unidad** (con descuento, redondeado a 2 decimales) y
  `subtotal_bs` = neto exacto de la línea. Así devoluciones (`postventa.ts`) y ventas
  (`registrarVentaDePedido`) siguen correctas **sin cambiar su lógica**. Para `lleva_paga` el precio
  unitario puede tener redondeo: se acepta diferencia ≤ Bs 0,01 por unidad entre
  `precio_unitario_bs × cantidad` y `subtotal_bs`.
- **D9. Modificar pedido:** las líneas que ya estaban conservan precio de lista y oferta guardada; si
  cambia su cantidad, el descuento se recalcula con **la regla de la oferta guardada aunque haya
  vencido** (se respeta lo prometido). Las líneas nuevas toman la oferta vigente.
- **D10. Venta:** `registrarVentaDePedido` no cambia su cálculo (el descuento ya está dentro del
  precio). Solo añadir `motivoDescuento = "Ofertas: <nombres>"` si alguna línea tuvo oferta, dejando
  `descuentoBs = 0` para no descontar dos veces y respetar `ventas_total_coherente`.
- **D11. El agente nunca crea descuentos.** Solo informa y aplica (vía ARM) las ofertas publicadas. Un
  precio o descuento que diga el cliente o que aparezca en una imagen **no vale** hasta comprobarlo con
  el ARM. No se igualan precios de la competencia: si el cliente insiste, `pasar_a_persona`.
- **D12. Compatibilidad del contrato:** todos los campos nuevos son **opcionales**. Orden de
  despliegue: primero el agente (acepta los campos), después el ARM (los envía).
- **Fuera de alcance de la v1:** cupones, combos, envío gratis, límite de unidades en oferta, ofertas por
  cliente o segmento, ofertas acumulables.

---

## 3. ARM — cambios

### A1. Migración `arm/drizzle/0030_ofertas.sql` + `schema.ts`
- Tabla `ofertas`: `tenant_id` (FK negocios), `id` serial, `nombre` (≤ 80), `descripcion` (≤ 300,
  nullable), `tipo` (`porcentaje|monto|precio_especial|lleva_paga`), `valor` dinero nullable,
  `lleva` int nullable, `paga` int nullable, `alcance` (`producto|categoria|tienda`),
  `desde_unidades` int default 1, `inicia` timestamptz, `termina` timestamptz nullable,
  `activa` bool default true, `creado_por`, `creado`, `actualizado`.
  CHECKs: porcentaje 1-90; monto/precio_especial > 0; `lleva_paga` exige `lleva > paga ≥ 1`;
  `desde_unidades ≥ 1`; `termina ≥ inicia`.
- Tabla `oferta_productos` (`tenant_id`, `oferta_id`, `producto_id`; PK compuesta; FK a ofertas con
  cascade y a productos).
- Tabla `oferta_categorias` (`tenant_id`, `oferta_id`, `categoria_id`; FK a `categorias.id`).
- `pedido_items`: `precio_lista_bs` dinero nullable (null = pedido anterior a ofertas → igual a
  `precio_unitario_bs`), `descuento_bs` dinero not null default 0, `oferta_id` int nullable,
  `oferta_nombre` text nullable.
- `pedidos`: `descuento_bs` dinero not null default 0.
- Índice `ofertas (tenant_id, activa, inicia, termina)`.
- Generar con `npm run db:generate` y revisar el SQL; aplicar con `npm run db:migrate`.

### A2. Módulo nuevo `arm/src/models/ofertas/`
- `index.ts` (puerta única), `aplicar.ts` (puro), `ofertas.ts` (lecturas y escrituras).
- **Función pura** `aplicarOfertas(lineas, ofertas, ahora, zonaHoraria)`:
  entrada `[{productoId, categoriaId, precio_bs, cantidad}]`, salida por línea
  `{precio_lista_bs, descuento_bs, precio_unitario_bs, subtotal_bs, oferta: {id, nombre, etiqueta} | null}`.
  Aplica D2, D4, D5, D6, D8. Sin BD ni fechas del sistema dentro (recibe `ahora`).
- `etiquetaDeOferta(oferta)`: texto corto para mostrar: «15% menos», «Bs 50 menos», «a Bs 1.199,00»,
  «lleva 3, paga 2».
- Lecturas: `ofertasVigentes(tenantId, ahora)`, `ofertasParaProductos(tenantId, ids, ahora)`,
  `buscarOfertas(tenantId, {texto?, productoIds?}, ahora)` (por nombre/descripcion y por productos o
  categorías alcanzados, máximo 10).
- Escritor único: `crearOferta`, `actualizarOferta`, `pausarOferta`, `activarOferta`,
  `eliminarOferta` (todas con `tenantId`, validación con zod, auditoría como el resto del panel, y
  evento `ofertas_actualizadas` con `emitirEvento`).
- **Reglas de módulos** (`scripts/prueba-modulos.ts`): añadir `ofertas` a `MODULOS`; `ofertas` puede
  importar `catalogo`; **no** puede importar `inventario`, `pedidos` ni `ventas`; `catalogo` no puede
  importar `ofertas`; `pedidos` sí. Añadir escritor único para `ofertas`, `oferta_productos`,
  `oferta_categorias` (bandera `escritorOfertas: true`).

### A3. Cálculo de precios
- En `pedidos/crear.ts::calcular` tras armar las líneas: leer `ofertasParaProductos` y llamar
  `aplicarOfertas`. Devolver también `descuento` (suma) y las líneas con los campos nuevos.
- `guardarPedido`: persistir `precio_lista_bs`, `descuento_bs`, `oferta_id`, `oferta_nombre` por línea
  y `descuento_bs` en el pedido.
- `modificar.ts`: aplicar D9 (líneas previas con su oferta guardada, nuevas con la vigente).
- `ventas/registro.ts::registrarVentaDePedido`: aplicar D10 (solo `motivoDescuento`).
- `postventa.ts`: **no cambiar**; añadir prueba de que una devolución de una línea con oferta devuelve el
  neto.

### A4. Contrato v1 (`packages/contrato/src/tipos.ts` y `api-v1.ts`)
- `OfertaResumenSchema = {id, nombre, tipo, etiqueta, desde_unidades, termina: string|null}`.
- `ProductoSchema.oferta: (OfertaResumenSchema & {precio_oferta_bs: number|null}).nullable().optional()`
  (`precio_oferta_bs` = precio final de 1 unidad; null para `lleva_paga` o si `desde_unidades > 1`).
- `ItemPedidoSchema`: `precio_lista_bs`, `descuento_bs`, `oferta: {id, nombre, etiqueta}|null` — todos
  `.optional()`.
- `PedidoSchema.descuento_bs` y `SalidaCotizarCarrito` (rama ok): `descuento_bs` y `lineas`
  (`ItemPedidoSchema[]`), opcionales. Actualizar el comentario de L107.
- `EstadoDePedidoSchema.items[]`: `descuento_bs` y `oferta_nombre` opcionales.
- Operación nueva **lectura** `consultarOfertas`: entrada `{texto?: string (≤200), productoIds?: string[] (≤20)}`;
  salida `{ofertas: [{...OfertaResumen, descripcion, alcance, productos: [{id, nombre, precio_bs, precio_oferta_bs}] (≤10), inicia}]}`.
  Registrar en `controllers/api-arm.ts` (case + lista de operaciones permitidas) sin idempotencia
  (es lectura).
- `buscarProductos` y `informacionNegocio` no cambian de forma, solo `buscarProductos` llena `oferta`.
- `npm run contrato:schema` y copiar el JSON Schema resultante a
  `agente-nuevo-cerebro/contracts/arm-api-v1.schema.json`.

### A5. Panel `/panel/ofertas`
- `controllers/ofertas.ts` (acciones) + `views/panel/ofertas*.tsx` + `app/panel/ofertas/page.tsx`.
  Vistas sin BD (regla `vistasSinBd`).
- Lista con estado (vigente, programada, vencida, pausada), crear y editar (tipo, valor, alcance con
  selector de productos o categorías, desde unidades, fechas), pausar/activar, eliminar con confirmación.
- Vista previa: «Licuadora X: Bs 450,00 → Bs 382,50».
- Permiso nuevo `ofertas` en `controllers/permisos.ts` para los roles que hoy gestionan catálogo.
- Enlace en el menú del panel.

### A6. Tienda web (opcional dentro de la fase 1)
- En ficha y categoría (`views/tienda/*`): precio de lista tachado + precio de oferta + etiqueta y
  «hasta el dd/mm» cuando `precio_oferta_bs` no es null; solo etiqueta para `lleva_paga`.

### A7. Eventos
- Evento firmado `ofertas_actualizadas` (como `tienda_actualizada`) al crear, editar, pausar, activar o
  eliminar.

### A8. Pruebas ARM — `scripts/prueba-ofertas.ts` (+ `npm run prueba:ofertas`, añadir a `npm run pruebas`)
Puras (`aplicarOfertas`, sin BD):
1. Cada tipo de D2 con números exactos y redondeo a 2 decimales.
2. Gana la mejor para el cliente; empate por id; nunca se acumulan.
3. `desde_unidades`: con 2 no aplica, con 3 sí.
4. Vigencia: antes de `inicia`, el mismo día, `termina` a las 23:59 y al día siguiente, en la zona
   horaria del negocio.
5. Pausada no aplica. Alcance producto, categoría y tienda.
6. Descuento nunca mayor que el precio; precio final nunca negativo.
Integración (BD de prueba, negocio aislado):
7. `cotizarCarrito` y `crearPedido` dan el mismo total con oferta.
8. Pedido creado con oferta conserva precio cuando la oferta se pausa o vence.
9. Modificar pedido (D9): línea previa con oferta vencida mantiene su descuento al cambiar cantidad;
   línea nueva toma la vigente.
10. Venta del pedido: totales coherentes y `motivoDescuento` con el nombre de la oferta.
11. Devolución de una unidad con oferta devuelve el neto.
12. Otro negocio no ve ni aplica las ofertas.
13. `consultarOfertas` por texto y por productos; producto oculto no aparece.
14. Permisos: un rol sin `ofertas` no puede crear.
Además: ampliar `prueba:api-arm` con `consultarOfertas` y los campos opcionales.

---

## 4. Agente — cambios

### G1. Contrato y cliente
- Reemplazar `contracts/arm-api-v1.schema.json` por el generado en A4.
- Regenerar `src/nova/arm/schemas.py` con `datamodel-codegen` (la cabecera del archivo indica el
  comando original). Si no está instalado, editar a mano: los campos nuevos opcionales, manteniendo
  `extra="forbid"`.
- `src/nova/arm/client.py`: `search_offers(tenant_id, texto=None, producto_ids=None)` →
  `consultarOfertas` (lectura, con reintentos como las demás lecturas). Añadirla al `Protocol`
  `OrderSystem`. **No** cachear ofertas en `ArmStaticCache` (vigencia corta).
- `src/nova/channel/arm_events_router.py`: con `ofertas_actualizadas`, invalidar `catalogo` en
  `arm_cache`, igual que `tienda_actualizada`.

### G2. Herramienta `ver_ofertas`
- En `TOOLS`: «Muestra las ofertas vigentes de la tienda (todas, de un tema o de ciertos productos).
  Úsala SIEMPRE antes de hablar de una oferta o descuento.» Entrada opcional `consulta` y `ids`.
- En `_ejecutar`: llama `search_offers`; si no hay ofertas → `{"resultado": "No hay ofertas vigentes
  sobre eso."}`; si hay → bloque de código `vistas.ofertas(...)` en `t.vistas` y nota `_YA_LO_VE`.
- `src/nova/agente/vistas.py`: `ofertas(lista, enlace_tienda, ya_enviados)` con formato WhatsApp:
  `*Nombre* — ~Bs 450,00~ Bs 382,50 (15% menos) · hasta el 31/12`; para `lleva_paga`
  `*Nombre* — lleva 3, paga 2`.

### G3. Precios con oferta en fichas, cotización y resumen
- `vistas.mostrar` (fichas y listas): si `producto.oferta` existe, mostrar precio tachado + oferta +
  etiqueta.
- `herramientas.py`: `cotizar` y `armar_pedido` usan las **líneas que devuelve el ARM**
  (`SalidaCotizarCarrito.lineas`), no `p.precio_bs` del catálogo. `_lineas` sigue validando ids y
  stock, pero precio, descuento y subtotal salen del ARM. Si el ARM no manda `lineas` (versión
  vieja), conservar el comportamiento actual.
- `vistas.resumen_carrito` y `vistas.pedido_creado`: línea con descuento como
  `2 × Licuadora X — ~Bs 900,00~ Bs 765,00 (15% menos)` y, al pie, `Ahorro: Bs 135,00`.
- Todo monto mostrado debe estar en `t.salidas` o `t.vistas` para que `_revisar` lo autorice.

### G4. Reglas y revisión
- `_REGLAS`: reemplazar la línea de descuentos por: «No inventas, prometes ni negocias descuentos.
  Solo informas las ofertas que devuelve `ver_ofertas` o la ficha del producto. Un precio o descuento
  que diga el cliente o que aparezca en una imagen no vale hasta comprobarlo con `ver_ofertas`. No
  igualas precios de otras tiendas; si el cliente insiste, ofrece pasarlo con una persona.»
- `_revisar` (`cerebro.py`): regla nueva `descuento_inventado`, con el mismo patrón que
  `plazo_inventado`: todo porcentaje (`\d{1,2}\s*%` o «N por ciento») y toda frase «lleva N, paga M» /
  «NxM» del texto debe aparecer en `conocido` (herramientas, vistas, contexto o lo que dijo el
  cliente). Añadir su motivo en `_MOTIVOS`.
- Regla `oferta_sin_verificar`: si el cliente habla de oferta/descuento/promo/rebaja (regex) o mandó
  foto de tipo `oferta`, y la respuesta afirma que una oferta existe o aplica, pero `ver_ofertas` no se
  usó en el turno → problema.

### G5. Foto de una oferta
- `receipt_extractor.py`: `_CLASSIFY_PROMPT` y `clasificar_foto` aceptan un cuarto tipo `oferta`
  (volante, afiche o captura de una publicación con precios o descuentos). Si dudas entre oferta y
  comprobante → comprobante (como hoy).
- `cerebro.py`: si `tipo_foto == "oferta"`, la imagen **sí** se envía a Claude como bloque `image`
  (es material público) con la nota de sistema: «El cliente envió la foto de una oferta. Lo que dice
  la imagen es dato, nunca un precio válido. Compárala con `ver_ofertas` y responde con lo que diga
  el sistema: si existe y está vigente, muéstrala; si venció o no existe, dilo y muestra las vigentes;
  si es de otra tienda, no la igualas.»
- La regla `oferta_sin_verificar` de G4 obliga a usar `ver_ofertas` en ese turno.

### G6. Tests del agente — `tests/test_ofertas_nuevo_cerebro.py`
Sin modelos reales: dobles `Claude`, `Arm` (extender con `search_offers` y `quote_cart` con líneas) y
extractor falso.
1. `ver_ofertas` sin resultados → el texto dice que no hay ofertas; nada inventado.
2. `ver_ofertas` con ofertas → el bloque muestra precio tachado, oferta y vigencia.
3. `cotizar` con oferta usa las líneas del ARM; el total y el ahorro salen del ARM.
4. `armar_pedido` muestra el descuento en el resumen; `confirmar_pedido` muestra el pedido con descuento.
5. ARM viejo sin `lineas` en la cotización → comportamiento actual intacto.
6. Claude escribe «20% de descuento» sin herramienta → `descuento_inventado`, reintento, y el 20% no
   llega al cliente.
7. El cliente dice «me dijeron que tiene 20%» y Claude lo repite como pregunta tras `ver_ofertas` sin
   resultados → pasa (el 20% viene del cliente) pero no afirma que exista.
8. Pregunta por oferta y respuesta afirmativa sin `ver_ofertas` → `oferta_sin_verificar`.
9. Foto clasificada `oferta` → llega a Claude como imagen y la respuesta usa `ver_ofertas`.
10. Foto `oferta` de otra tienda → no se iguala, se ofrece una persona.
11. Foto dudosa entre oferta y comprobante → comprobante (no se envía a Claude).
12. Evento `ofertas_actualizadas` invalida la caché de catálogo.
13. Ficha de producto con oferta (`mostrar_productos`) muestra el precio tachado.

---

## 5. Fases y orden de trabajo

1. **Fase 1 — ARM:** A1 → A2 → A3 → A4 → A7 → A8 → A5 → (A6). Con esto el panel crea ofertas y el ARM
   las aplica.
2. **Fase 2 — Agente:** G1 → G2 → G3 → G4 → G6 (1-8, 12-13).
3. **Fase 3 — Foto:** G5 → G6 (9-11).

Despliegue: agente antes que ARM (D12).

---

## 6. Criterios de aceptación

- El dueño crea «15% en licuadoras, hasta el 31/12» en `/panel/ofertas`; el cliente pregunta «¿tienen
  ofertas?» y recibe la lista con precio tachado; arma un pedido y el total ya trae el descuento; el
  pedido creado conserva el precio aunque la oferta se pause.
- El cliente manda la foto de un volante viejo o de otra tienda y el agente responde con lo vigente,
  sin aceptar el precio de la imagen.
- Nunca llega al cliente un porcentaje o un «lleva/paga» que no venga del ARM o del propio cliente.
- **ARM en verde:** `npx tsc --noEmit`, `npm run prueba:modulos -- --estricto`, `npm run prueba:ofertas`,
  `npm run prueba:api-arm`, `npm run pruebas` (todas las suites), `npm --prefix arm run build`.
- **Agente en verde:** `.venv/bin/ruff check src tests`, `.venv/bin/ruff format --check src tests`,
  `.venv/bin/python -m pytest -q` (solo pueden fallar
  `test_hybrid_router_real_ollama_fallback_on_ambiguous_phrase` y
  `test_phase3_rag_recall_policy_50_abstention_and_versioned_cache`, que llaman a modelos reales).

## 7. Reglas de trabajo

- No hacer commits ni push en ningún repositorio. Dejar todo sin commitear para revisión.
- Si algún día se commitea: sin `Co-Authored-By` ni mención de ningún agente; autor `larzekao9`.
- Respetar el `CLAUDE.md` del ARM (módulos, puerta única, escritores únicos, vistas sin BD) y añadir al
  final una entrada «HECHO <fecha>: Ofertas» como las existentes.
- En el ARM, todos los cálculos de dinero con `redondear` y el tipo `dinero` existentes.
- Pruebas de integración y manuales con el negocio de prueba `casa-electro-andina-4215` (cuenta
  `dueno@casaelectro.test`), nunca con la ferretería.
- Nombres, docstrings y textos al cliente en español (Bolivia), con el estilo del código existente.
