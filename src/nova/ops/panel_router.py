"""Capa 7: Panel humano de aprobación de pagos con autenticación, roles y auditoría (D4, Fase 5)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from nova.config import get_settings
from nova.execution.payments_service import (
    PanelAuthorizationError,
    PaymentsService,
    hash_panel_token,
)
from nova.infra.db import get_db_connection
from nova.infra.storage import get_storage_backend

router = APIRouter(prefix="/panel", tags=["panel"])


class PanelActor(BaseModel):
    """Usuario autenticado del panel de aprobación."""

    tenant_id: str
    username: str
    role: str


class PaymentDecisionRequest(BaseModel):
    """Cuerpo de solicitud para aprobar o rechazar un comprobante."""

    notes: str = ""


async def require_panel_actor(
    x_panel_token: str | None = Header(default=None, alias="X-Panel-Token"),
) -> PanelActor:
    """Autentica al revisor humano mediante X-Panel-Token (SHA-256 en panel_users)."""
    if not x_panel_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Panel-Token header",
        )

    token_hash = hash_panel_token(x_panel_token)
    settings = get_settings()
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT tenant_id, username, role
            FROM panel_users
            WHERE api_token_sha256 = %s AND active = TRUE
            LIMIT 1
            """,
            (token_hash,),
        )
        row = await cur.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive panel token",
        )

    return PanelActor(
        tenant_id=str(row["tenant_id"]),
        username=str(row["username"]),
        role=str(row["role"]),
    )


@router.get("/payments/pending")
async def list_pending_payments(
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Lista comprobantes pendientes o escalados con discrepancias y datos del pedido."""
    settings = get_settings()
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT
                pr.id AS receipt_id,
                pr.order_id,
                o.order_code,
                o.total_cents AS order_total_cents,
                o.currency,
                o.status AS order_status,
                pr.operation_number,
                pr.extracted_amount_cents,
                pr.extracted_recipient,
                pr.extracted_payer,
                pr.discrepancies_json,
                pr.validation_status,
                pr.review_status,
                pr.sla_due_at,
                pr.media_file_id,
                pr.created_at
            FROM payment_receipts pr
            JOIN orders o ON o.id = pr.order_id
            WHERE pr.tenant_id = %s
              AND pr.review_status IN ('pending_review', 'escalated')
            ORDER BY pr.sla_due_at ASC, pr.id ASC
            """,
            (actor.tenant_id,),
        )
        rows = list(await cur.fetchall())

    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["image_url"] = (
            f"/panel/payments/{r['receipt_id']}/image" if r["media_file_id"] else None
        )
        items.append(item)
    return {"actor": actor.username, "role": actor.role, "pending": items}


@router.post("/payments/{receipt_id}/approve")
async def approve_payment(
    receipt_id: int,
    body: PaymentDecisionRequest | None = None,
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Aprueba un pago (solo humanos con rol approver o supervisor)."""
    settings = get_settings()
    service = PaymentsService()
    notes = body.notes if body else ""

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            result = await service.human_decide_payment(
                conn,
                tenant_id=actor.tenant_id,
                receipt_id=receipt_id,
                decision="approve",
                actor_username=actor.username,
                actor_role=actor.role,
                notes=notes,
            )
            await conn.commit()
            return result
        except PanelAuthorizationError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/payments/{receipt_id}/reject")
async def reject_payment(
    receipt_id: int,
    body: PaymentDecisionRequest | None = None,
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> dict[str, Any]:
    """Rechaza un pago (solo humanos con rol approver o supervisor)."""
    settings = get_settings()
    service = PaymentsService()
    notes = body.notes if body else ""

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            result = await service.human_decide_payment(
                conn,
                tenant_id=actor.tenant_id,
                receipt_id=receipt_id,
                decision="reject",
                actor_username=actor.username,
                actor_role=actor.role,
                notes=notes,
            )
            await conn.commit()
            return result
        except PanelAuthorizationError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/payments/{receipt_id}/image")
async def get_receipt_image(
    receipt_id: int,
    actor: PanelActor = Depends(require_panel_actor),  # noqa: B008
) -> Response:
    """Devuelve la imagen original privada del comprobante al revisor autenticado (§7)."""
    settings = get_settings()
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT mf.storage_key, mf.mime_type
            FROM payment_receipts pr
            JOIN media_files mf ON mf.id = pr.media_file_id
            WHERE pr.tenant_id = %s AND pr.id = %s
            """,
            (actor.tenant_id, receipt_id),
        )
        row = await cur.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Imagen de comprobante no encontrada",
        )

    storage = get_storage_backend(settings)
    content = storage.read_bytes(str(row["storage_key"]))
    return Response(content=content, media_type=str(row["mime_type"]))


@router.get("/ui", response_class=HTMLResponse)
async def approval_panel_ui() -> str:
    """Panel web liviano para revisión y aprobación humana de comprobantes."""
    return """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <title>Nova — Panel de Aprobación de Pagos</title>
  <style>
    body {
      font-family: system-ui, sans-serif;
      max-width: 960px;
      margin: 2rem auto;
      padding: 0 1rem;
      color: #111;
    }
    .bar { display: flex; gap: 0.5rem; margin-bottom: 1.5rem; }
    input { padding: 0.5rem; flex: 1; }
    button { padding: 0.5rem 1rem; cursor: pointer; border-radius: 6px; border: 1px solid #ccc; }
    .approve { background: #15803d; color: #fff; border: none; }
    .reject { background: #b91c1c; color: #fff; border: none; }
    .card { border: 1px solid #ddd; border-radius: 8px; padding: 1rem; margin-bottom: 1rem; }
    .flag {
      background: #fef3c7;
      color: #92400e;
      padding: 0.2rem 0.5rem;
      border-radius: 4px;
      margin-right: 0.3rem;
      font-size: 0.85rem;
    }
  </style>
</head>
<body>
  <h1>Nova — Panel de Aprobación Humana de Pagos</h1>
  <div class="bar">
    <input id="token" type="password" placeholder="Ingresa tu X-Panel-Token" />
    <button onclick="loadPending()">Cargar pendientes</button>
  </div>
  <div id="list"></div>
  <script>
    async function loadPending() {
      const token = document.getElementById('token').value;
      const res = await fetch('/panel/payments/pending', { headers: { 'X-Panel-Token': token } });
      const el = document.getElementById('list');
      if (!res.ok) { el.innerHTML = '<p>Error de autenticación o permisos.</p>'; return; }
      const data = await res.json();
      if (!data.pending.length) { el.innerHTML = '<p>No hay comprobantes pendientes.</p>'; return; }
      el.innerHTML = data.pending.map(p => {
        const exp = (p.order_total_cents / 100).toFixed(2);
        const ext = p.extracted_amount_cents != null
          ? (p.extracted_amount_cents / 100).toFixed(2)
          : 'N/A';
        const flags = (p.discrepancies_json || [])
          .map(d => `<span class="flag">${d}</span>`).join('') || 'Sin discrepancias';
        return `
        <div class="card">
          <h3>Pedido ${p.order_code} — Estado: ${p.review_status}</h3>
          <p>Esperado: ${p.currency} ${exp} | Extraído: ${ext} |
             Operación: ${p.operation_number || 'N/A'}</p>
          <p>${flags}</p>
          <button class="approve" onclick="decide(${p.receipt_id}, 'approve')">Aprobar pago</button>
          <button class="reject" onclick="decide(${p.receipt_id}, 'reject')">Rechazar</button>
        </div>`;
      }).join('');
    }
    async function decide(id, action) {
      const token = document.getElementById('token').value;
      const notes = prompt('Nota de auditoría (opcional):') || '';
      await fetch(`/panel/payments/${id}/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Panel-Token': token },
        body: JSON.stringify({ notes })
      });
      loadPending();
    }
  </script>
</body>
</html>"""
