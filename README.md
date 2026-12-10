# Nova

Agente de IA para atención al cliente y venta de productos por WhatsApp (canal Kapso).
Responde con catálogo y políticas reales, arma el pedido, calcula el envío desde la base de datos y lleva al cliente hasta el pago. El pago es **manual**: Nova registra el comprobante y una persona lo aprueba desde un panel.

## Reglas de diseño

- **El LLM propone, el código dispone.** Precios, envío, stock y estados salen de la base de datos, nunca del texto generado (verificador de salida).
- **Nova no mueve dinero.** No existe una herramienta `confirmar_pago` ni de reembolso: solo personas, desde el panel.
- **El webhook solo guarda y responde 200.** Todo se procesa desde una bandeja en Postgres, con idempotencia y un turno a la vez por cliente.
- **Modelos intercambiables** detrás de un gateway (Ollama local; otro proveedor después) con cadena de respaldo.
- **Nada se despliega sin pasar las evals** (64 casos como compuerta de CI).

## Arquitectura

```mermaid
flowchart TB
    subgraph L1["Capa 1 · Canal y entrada"]
        C[Cliente WhatsApp] --> K[Kapso] --> R["Receptor<br/>verifica firma, responde 200"] --> B[(Bandeja de entrada)]
    end
    subgraph L2["Capa 2 · Entrada segura"]
        I[Idempotencia] --- ID[Identidad del contacto] --- G[Guardrails<br/>inyección y PII] --- W[Ventana de 24 h<br/>y plantillas]
    end
    subgraph L3["Capa 3 · Contexto y configuración"]
        P[Identidad de empresa] --- PF[Perfil del cliente] --- M[Memoria con origen] --- RAG[RAG<br/>catálogo y FAQ]
    end
    subgraph L4["Capa 4 · Orquestación (LangGraph)"]
        RT{Router<br/>reglas + LLM} --> A1[Atención<br/>solo lectura]
        RT --> A2[Ventas<br/>pedido y envío]
        RT --> A3[Pagos<br/>solo registra]
        RT --> A4[Postventa]
    end
    subgraph L5["Capa 5 · Ejecución y control"]
        T[Tools con lista blanca] --- PO[Políticas y roles] --- V[Verificador de salida] --- H[Aprobación humana con plazo]
    end
    subgraph L6["Capa 6 · Infraestructura"]
        LLM["Gateway de modelos<br/>Ollama / nube"] --- DB[("PostgreSQL + pgvector")] --- ST[Almacén privado<br/>de comprobantes]
    end
    subgraph L7["Capa 7 · Operación y humano"]
        O[Trazas y costos] --- KS[Kill switch y degradación] --- PN[Panel de pagos] --- OUT[Bandeja de salida]
    end
    B --> L2 --> L3 --> L4 --> L5 --> L6 --> L7
```

### Flujo del pedido y del pago

```mermaid
stateDiagram-v2
    [*] --> borrador
    borrador --> confirmado_por_cliente
    confirmado_por_cliente --> esperando_pago
    esperando_pago --> comprobante_recibido: cliente envía imagen
    comprobante_recibido --> en_revision: extractor + validaciones
    en_revision --> pagado: solo una persona
    en_revision --> rechazado: solo una persona
    rechazado --> esperando_pago: reenvío de comprobante
    esperando_pago --> expirado: vence el plazo, libera stock
    pagado --> [*]
```

## Estructura

| Carpeta (`src/nova`) | Capa | Contenido |
|---|---|---|
| `channel/` | 1 | Webhook de Kapso, parser, adaptador, bandejas |
| `security/` | 2 | Firma del webhook, guardrails, PII, ventana de 24 h, silencio por traspaso |
| `context/` | 3 | Prompts, ingesta y RAG, memoria de largo plazo |
| `orchestration/` | 4 | Grafo LangGraph, router híbrido, estado, bloqueo por turno |
| `execution/` | 5 | Pedidos, máquina de estados, pagos, extractor de comprobantes, verificador, registro de tools |
| `infra/` | 6 | Gateway de modelos, base de datos, almacenamiento |
| `ops/` | 7 | Observabilidad, degradación, panel de pagos, endpoints de operación |

## Requisitos

- Python 3.13 y [uv](https://docs.astral.sh/uv/)
- PostgreSQL 16 con la extensión pgvector
- [Ollama](https://ollama.com) con un modelo de chat, uno de visión y `bge-m3` para embeddings

## Puesta en marcha local

```bash
uv sync
cp .env.example .env        # ajusta DATABASE_URL y los modelos de Ollama
uv run alembic upgrade head
uv run uvicorn nova.main:app --reload
```

Sin Kapso solo funcionan las pantallas de apoyo:

- `http://localhost:8000/panel/ui`: panel de aprobación de pagos
- `http://localhost:8000/docs`: documentación interactiva de la API
- `http://localhost:8000/health`: estado del servicio

## Pruebas y calidad

```bash
uv run pytest
uv run ruff check src
uv run mypy src
```

## Documentos de diseño

- [PROPUESTA.md](PROPUESTA.md): propuesta inicial (parcialmente superada)
- [ANALISIS_ROBUSTEZ.md](ANALISIS_ROBUSTEZ.md): escenarios de falla y decisiones para producción
- [PLAN_DESARROLLO_FINAL.md](PLAN_DESARROLLO_FINAL.md): plan vigente por fases y decisiones abiertas
