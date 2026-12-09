# Propuesta de desarrollo — Agente de atención y ventas

**Stack:** LangGraph · Ollama (local) · PostgreSQL + pgvector · HTTP hacia CRM
**Base teórica:** clase "Patrones de diseño agéntico" (partes 1 y 2) — el agente = LLM + *harness* (bucle, reglas, herramientas, memoria).

---

## 1. Objetivo

Un agente que atiende clientes (preguntas, estado de pedidos, postventa) y vende productos (recomendar, cotizar, cerrar), y que **ejecuta acciones reales en un CRM vía HTTP**, con memoria de la conversación, aprendizaje de preferencias del cliente y control humano sobre acciones de riesgo.

## 2. Principio rector (de las clases)

> "Empiecen siempre con lo más simple: una llamada al LLM → un workflow → recién un agente. Más autonomía = más costo y más riesgo."
> "Si el agente falla, casi siempre el problema está en el harness, no en el modelo."

Consecuencia para este proyecto: con un modelo local de 8B, **el código decide el camino (router + workflow) y el LLM solo decide dentro de un nodo acotado**. Se sube a ReAct únicamente donde haga falta explorar.

## 3. Patrones elegidos (mapa de las 9 patrones de la clase)

| Patrón | ¿Se usa? | Dónde |
|---|---|---|
| **Router / enrutamiento a especialistas** | **Sí, es la columna vertebral** | Clasifica la intención y deriva a atención, ventas, postventa o humano |
| **Tool Use** | Sí (base de todo) | Herramientas HTTP al CRM y búsqueda en catálogo |
| **Human in the loop** | Sí | Aprobación de acciones que escriben o cuestan dinero |
| **Prompt chaining con compuerta** | Sí | Flujo de venta: calificar → recomendar → cotizar → confirmar |
| **ReAct** | Acotado | Solo postventa/diagnóstico ("¿por qué mi pedido no llega?"), con tope de pasos |
| **Paralelización** | Opcional | Consultar stock, historial y precio a la vez (baja latencia) |
| Planning / Plan-Execute | No en v1 | Tareas de un paso; no justifican el costo |
| CodeAct | No | Ejecutar código generado es innecesario y peligroso aquí |

Las clases lo dicen explícito: los patrones **se combinan** (router → ReAct → Tool Use). Es exactamente este diseño.

## 4. Arquitectura

```
Canal (WhatsApp / web) ──► API FastAPI ──► Grafo LangGraph
                                             │
  cargar_contexto  (memoria corta + larga del cliente, pgvector)
        │
  router (intención, salida estructurada + umbral de confianza)
        ├─► atención     → RAG sobre FAQ/políticas  (Tool Use, solo lectura)
        ├─► ventas       → chain: calificar→buscar→cotizar→[aprobar]→cerrar
        ├─► postventa    → ReAct acotado (máx. N pasos, solo lectura)
        └─► humano       → handoff con resumen
        │
  guardarraíles (validación de args, permisos, límites)
        │
  actualizar_memoria (resumen + hechos del cliente)
                                             │
                      Tools HTTP (httpx) ──► CRM
        Checkpointer + Store: PostgreSQL (+ pgvector)
        LLM: Ollama (chat + embeddings)
```

## 5. Enrutamiento (detalle)

- **Router híbrido en 2 capas:**
  1. *Reglas baratas* (palabras clave, comandos, estado de la conversación: si hay una cotización abierta, sigue en ventas).
  2. *LLM clasificador* con salida estructurada (Pydantic): `{intencion, confianza, entidades}`.
- **Umbral de confianza:** si `confianza < 0.6` → pregunta aclaratoria; no adivina.
- **Categorías iniciales:** `faq`, `consulta_pedido`, `ventas`, `postventa`, `queja/humano`, `otro`.
- **Cada especialista tiene su propio prompt, sus propias 3–5 herramientas y su tope de pasos.** Un 8B elige mejor entre 4 herramientas que entre 20.
- **Re-enrutamiento:** el estado guarda `intencion_actual`; si el cliente cambia de tema a mitad de flujo, el router puede reenviar sin perder el contexto.
- **Modelo para el router:** uno pequeño y rápido (`llama3.2` 2 GB) si alcanza en las pruebas; `qwen3:8b` para los especialistas. La clase propone justo esto: trabajo simple a modelo barato.

## 6. Memoria y aprendizaje

LangGraph separa dos capas (doc oficial): **checkpointer** = memoria de la conversación (por `thread_id`); **store** = memoria de largo plazo entre conversaciones. Ambos tienen implementación para Postgres, y el store soporta búsqueda semántica.

| Capa | Qué guarda | Cómo |
|---|---|---|
| **Corta** | Mensajes del hilo actual | Checkpointer Postgres; recorte/resumen cuando crece (evita contexto desbordado y checkpoints infinitos) |
| **Perfil del cliente** (larga, estructurada) | Nombre, idioma, productos comprados, presupuesto, preferencias | Tabla propia + espejo del CRM (el CRM es fuente de verdad) |
| **Episódica** (larga, semántica) | Resúmenes de conversaciones pasadas, objeciones, qué funcionó | Store con embeddings (pgvector) |
| **Conocimiento** (RAG) | Catálogo, FAQ, políticas, manuales | Tabla `documentos` con chunks + embeddings |

**Aprendizaje (en el sentido práctico, sin reentrenar el modelo):**
- Al cerrar cada conversación, un nodo extrae *hechos del cliente* y un *resumen*; se guardan con embedding.
- Al iniciar una nueva, se recuperan los recuerdos más relevantes (no todos) y se inyectan al prompt.
- Bucle de mejora: las conversaciones mal resueltas (escaladas, rechazadas por el humano) se etiquetan y alimentan el conjunto de evaluación y los ejemplos *few-shot* del prompt. La clase advierte que reentrenar (LoRA/QLoRA) es caro y poco práctico; RAG + memoria es la vía correcta.
- **Regla de higiene:** la memoria nunca guarda datos sensibles innecesarios, tiene fecha y se puede borrar por cliente.

## 7. Base vectorial: PostgreSQL + pgvector

**Por qué pgvector y no una base vectorial aparte:** una sola base para checkpoints, perfil, documentos y vectores; transacciones ACID, JOINs (filtrar por cliente/producto/idioma junto con la similitud), un solo backup. Documentación oficial: soporta vectores, búsqueda exacta y aproximada, distancia coseno, índices HNSW e IVFFlat, y requiere Postgres 15+.

**Estado de tu máquina (verificado):** PostgreSQL 16.15 corriendo vía Homebrew; **pgvector no está instalado** (no aparece como extensión disponible); **no tienes modelo de embeddings en Ollama**. Ambos se resuelven en la fase 1:
- `brew install pgvector` y `CREATE EXTENSION vector;` (alternativa: contenedor Docker `pgvector/pgvector`; tienes Docker 29.3).
- Un modelo de embeddings en Ollama (el endpoint `/api/embed` devuelve vectores normalizados; la doc indica usar el mismo modelo para indexar y consultar). **Candidato a validar:** `nomic-embed-text` o `bge-m3` (mejor para español). No lo he probado aún; se decide midiendo recall sobre tus propios textos.

**Diseño inicial de tablas** (esquema `agente`):

```sql
CREATE EXTENSION IF NOT EXISTS vector;

documentos(id, fuente, tipo, titulo, contenido, metadata jsonb, actualizado_en)
chunks(id, documento_id → documentos, orden, texto, embedding vector(N), metadata jsonb)
recuerdos(id, cliente_id, tipo, texto, embedding vector(N), importancia, creado_en, expira_en)
eventos_accion(id, thread_id, herramienta, args jsonb, idempotency_key UNIQUE, estado, resp jsonb, creado_en)  -- auditoría
-- + tablas de checkpoint/store que crea LangGraph con .setup()

CREATE INDEX ON chunks    USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ON recuerdos USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ON recuerdos (cliente_id);
```

- **HNSW** (no requiere fase de entrenamiento, buen recall) para empezar; IVFFlat solo si el volumen lo exige.
- **Filtro + similitud:** la doc de pgvector advierte que filtrar con `WHERE` sobre un índice aproximado puede devolver menos resultados; se mitiga con índice en la columna de filtro y *iterative scans* (`hnsw.iterative_scan`) o filtrando por cliente antes.
- **N (dimensión)** depende del modelo de embeddings elegido; se fija al elegirlo y no se mezcla.

**Tipo de RAG (de la clase):** empezar con *Naive RAG* (la clase mostró su límite: no entiende contexto/negaciones) y subir a **RAG autocrítico** — tras recuperar, un paso verifica si el fragmento realmente responde la pregunta; si no, reformula o escala. Híbrido (vector + texto completo `tsvector` de Postgres) mejora términos exactos como SKUs.

## 8. Integración con sistemas externos por HTTP (CRM, ARM u otros)

> **Investigación sobre "ARM":** una búsqueda web no encontró ninguna categoría estándar de software llamada ARM (relationship management). La sigla que más aparece en contextos de APIs y agentes es *Azure Resource Manager* (infraestructura en la nube, con operaciones largas y asíncronas), lo cual no encaja con atención y ventas salvo que el proyecto sea de infraestructura. También puede ser un término interno del negocio. Hace falta que el usuario lo defina.
>
> **Pendiente de aclarar:** el pedido original menciona "ARM o CRM". En la primera versión de esta propuesta se asumió que "ARM" era una errata de CRM. Si es otro sistema distinto, el diseño ya lo soporta: cada sistema es un adaptador independiente con la misma interfaz y el agente puede hablar con varios a la vez.

- **Patrón adaptador:** una interfaz `SistemaExterno` por tipo de operación y un adaptador `httpx` por cada sistema real (`CRMAdapter`, `ARMAdapter`, ...). El grafo solo conoce la interfaz, nunca el sistema concreto.
- **Registro de herramientas por sistema:** cada adaptador declara sus tools (nombre, descripción, esquema Pydantic, nivel de riesgo). El router entrega a cada especialista solo las tools que le tocan.
- **Un sistema o varios:** si ARM y CRM son distintos, se registran ambos; si es uno solo, se registra uno.

- **Capa adaptadora:** una interfaz `CRMClient` (buscar_cliente, crear/actualizar_lead, consultar_pedido, crear_cotizacion, crear_pedido, registrar_nota). Detrás, un cliente `httpx` específico del CRM real → cambiar de CRM no toca el grafo.
- **Mientras no se defina el CRM:** un **mock** FastAPI con la misma interfaz y datos de prueba en Postgres.
- **Robustez:** timeouts, reintentos con *backoff* solo en lecturas, errores tipificados que el agente puede explicar al cliente.
- **Idempotencia obligatoria en escrituras:** clave de idempotencia por acción, guardada en `eventos_accion`. Motivo (doc de LangGraph): al reanudar tras un `interrupt`, el nodo se re-ejecuta desde el inicio; lo que ocurra antes debe ser idempotente o se duplican registros.
- **MCP opcional:** las herramientas pueden exponerse como servidor MCP para reutilizarlas desde otros clientes; en v1 son funciones Python simples con esquema Pydantic.
- **Secretos:** tokens del CRM en variables de entorno, nunca en el prompt ni en la memoria.

## 9. Guardarraíles y Human in the loop

Niveles de riesgo (los mismos tres que explicó la clase):

| Nivel | Ejemplos | Comportamiento |
|---|---|---|
| **Automático** | Buscar producto, ver stock, consultar pedido, leer política | Se ejecuta sin preguntar |
| **Notificar** | Crear lead, registrar nota, descuento ≤ X% | Se ejecuta y avisa |
| **Aprobación** | Crear pedido, descuento > X%, reembolso, datos sensibles | `interrupt()` → espera aprobación humana; se reanuda con `Command(resume=...)` |

Los umbrales (X%, montos) son configurables y **los decide el negocio**.
Otros guardarraíles (errores comunes que listó la clase): tope de pasos en todo bucle, herramientas bien descritas, **el código valida lo que el modelo propone** (precio y stock siempre salen del CRM, nunca del LLM), y el agente no recibe credenciales ni acceso a nada fuera de su lista de herramientas. Los mensajes de clientes se tratan como datos, no como instrucciones (anti prompt-injection).
Requisito técnico: checkpointer persistente; la aprobación puede tardar minutos o días.

## 10. Modelos: gateway intercambiable (actualizado)

**Decisión:** el grafo nunca llama a Ollama directamente. Llama a un **gateway de modelos** con una interfaz fija (chat con tools, salida estructurada, embeddings). Cambiar de Ollama local a otro proveedor es configuración, no reescritura. Cadena de respaldo: primario → respaldo → modo sin LLM → humano (ver `ANALISIS_ROBUSTEZ.md` §5).

**Límite de hardware verificado:** MacBook Pro Apple M5 con **16 GB de RAM**. En el catálogo de Ollama, `qwen3.8:27b` pesa 18 GB y `qwen4:35b-a3b` 36 GB: **no caben** en esta máquina. Con 16 GB hay que dejar memoria para el sistema, Postgres y el contexto (KV cache), así que el techo realista local son modelos de unos 8 a 14B cuantizados. Un modelo "potente" de verdad requiere otro equipo con más memoria o un proveedor externo.
Los modelos de Ollama marcados "cloud" usan la misma API, pero envían los prompts a un tercero; evaluarlo antes de mandar datos de clientes.


| Rol | Candidato | Nota |
|---|---|---|
| Router | `llama3.2` (2 GB) | Rápido; validar precisión de clasificación |
| Especialistas / ventas | `qwen3:8b` (5.2 GB) | Ya instalado; **hay que confirmar tool calling** |
| Embeddings | `nomic-embed-text` / `bge-m3` | A instalar y comparar |
| Escalar si no alcanza | Modelo mayor local o API | Decisión por métricas, no por intuición |

La clase insiste en que un buen flujo permite que "hasta un modelo chico" funcione. El plan lo valida con evaluación antes de subir de modelo.

## 11. Estructura del proyecto

```
agente/
  pyproject.toml            # uv, Python 3.12/3.13
  .env.example
  src/agente/
    config.py  estado.py  grafo.py
    nodos/  (cargar_contexto, router, atencion, ventas, postventa, humano, memoria)
    herramientas/  (crm.py, catalogo.py, politicas.py)
    crm/  (interfaz.py, cliente_http.py, mock/)
    memoria/  (store.py, resumen.py, recuerdos.py)
    rag/  (ingesta.py, recuperar.py, critica.py)
    api/  (main.py)
  db/  (schema.sql, migraciones)
  evals/  (conversaciones.jsonl, run_evals.py)
  tests/
  docker-compose.yml        # opcional: postgres+pgvector
```

## 12. Fases, entregables y criterio de "hecho"

| Fase | Contenido | Criterio de aceptación |
|---|---|---|
| **0. Entorno** (0.5 d) | uv + Python 3.12/3.13, pgvector, modelo de embeddings, BD `agente` | `SELECT '[1,2,3]'::vector` OK; embedding de prueba guardado |
| **1. Núcleo** (2 d) | Grafo mínimo, Ollama, checkpointer Postgres, prueba de tool calling real | Conversación que sobrevive a reiniciar el proceso |
| **2. Router** (2 d) | Router híbrido + 3 especialistas vacíos, salida estructurada | ≥ 90 % de acierto en 50 frases etiquetadas |
| **3. RAG** (3 d) | Ingesta, chunking, pgvector HNSW, RAG autocrítico | Recall@5 medido; responde "no sé" si no hay evidencia |
| **4. CRM** (3 d) | Interfaz + mock + cliente httpx, herramientas, idempotencia | Todas las tools con tests; reintento no duplica |
| **5. Ventas + HITL** (3 d) | Chain con compuerta, `interrupt()`, niveles de riesgo | Pedido > umbral queda pausado y se reanuda correctamente |
| **6. Memoria larga** (2–3 d) | Perfil, recuerdos episódicos, resumen, expiración/borrado | Un dato dicho hace 2 conversaciones se usa correctamente |
| **7. Evaluación** (continuo) | 30–50 conversaciones, métricas, comparación de modelos | Tabla: tool correcta, args válidos, escalamientos, latencia |
| **8. Canal y despliegue** (2–3 d) | API FastAPI + streaming, canal (Kapso/WhatsApp o web), logs/trazas | Demo extremo a extremo |

Total estimado: ~3 a 4 semanas de trabajo parcial. Las estimaciones son orientativas.

## 13. Evaluación

- Conjunto dorado de conversaciones (reales cuando existan; sintéticas al inicio).
- Métricas: acierto del router, herramienta correcta, argumentos válidos, *groundedness* (respuesta apoyada en lo recuperado), tasa de escalamiento, latencia por turno, costo (tokens/energía), acciones no autorizadas = **0**.
- Trazas con LangSmith o logging propio de cada paso del grafo (pensar → acción → observación).

## 14. Riesgos y mitigaciones

| Riesgo | Mitigación |
|---|---|
| Modelo 8B local falla al llamar herramientas | Router + pocas tools por nodo + validación Pydantic + evaluación temprana |
| Respuestas inventadas (precio, stock) | Esos datos solo vienen de tools; el prompt prohíbe responder sin evidencia |
| Duplicados al reanudar tras aprobación | Idempotencia + efectos secundarios después del `interrupt` |
| Bucles infinitos / costo | Tope de pasos en todo bucle |
| Memoria con datos sensibles o desactualizada | Expiración, borrado por cliente, CRM como fuente de verdad |
| Prompt injection desde el cliente | Mensajes como datos; permisos validados en servidor |
| Latencia local | Modelo pequeño para el router, paralelizar lecturas, streaming |
| Compatibilidad de Python 3.14 con las librerías | Entorno aislado con 3.12/3.13 (no verificado en 3.14) |

## 15. Decisiones abiertas (necesito tu respuesta)

1. **¿Qué es "ARM" y cuál es el CRM?** ¿Son el mismo sistema o dos distintos? ¿Tienen API REST documentada? (HubSpot, Zoho, Odoo, propio…). Hasta entonces usamos un mock por cada uno.
2. **Canal:** WhatsApp (tienes Kapso conectado), web u otro.
3. **Negocio:** qué se vende, idioma (¿español?), volumen aproximado de catálogo y FAQ.
4. **Acciones permitidas** en el CRM y **umbrales** de descuento/monto para aprobación.
5. **Uso:** ¿es para producción real o es el proyecto del parcial (presentación individual de 5 min con diagrama y patrón de diseño propio)? Si es el parcial, conviene priorizar fases 1–5 y preparar el diagrama de los patrones combinados (router + RAG autocrítico + HITL).

---

### Fuentes
- Transcripciones de clase (patrones de diseño agéntico, partes 1 y 2; agentes y harness) — archivo del curso.
- LangGraph: [overview](https://docs.langchain.com/oss/python/langgraph/overview), [persistence](https://docs.langchain.com/oss/python/langgraph/persistence), [memory](https://docs.langchain.com/oss/python/langgraph/add-memory), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts), [workflows y agentes](https://docs.langchain.com/oss/python/langgraph/workflows-agents).
- [ChatOllama](https://docs.langchain.com/oss/python/integrations/chat/ollama), [Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling), [Ollama embeddings](https://docs.ollama.com/capabilities/embeddings).
- [pgvector](https://github.com/pgvector/pgvector).
