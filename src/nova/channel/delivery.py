"""Qué pasa con un mensaje después de generarlo: reintentos, fallos y confirmaciones.

`sent` = el proveedor lo aceptó. Entregado y leído solo si el proveedor lo avisa.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from nova.channel.models import ChannelSendError
from nova.ops.observability import emit_operational_alert

logger = structlog.get_logger(__name__)

# Espera antes de cada reintento, en segundos; después, siempre la última. El mensaje no se da por
# perdido mientras Kapso no funcione: lo vence `EXPIRE_HOURS`.
RETRY_DELAYS = (30, 60, 120)
# Desde este intento, si a otros sí les llega, el problema es de este mensaje.
INTENTOS_PROPIOS = 8
# Sin saldo, plan agotado, clave o permiso, demasiados pedidos: le pasa al servicio, no al mensaje.
_DEL_SERVICIO = {401, 402, 403, 408, 429}
# Un corte esperando respuesta pudo haber llegado: se repite poco para no duplicar.
MAX_DUDOSOS = 2
# Un pendiente más viejo que esto ya no contesta nada.
EXPIRE_HOURS = 24
_STATUS_EVENTS = {
    "whatsapp.message.sent": "sent",
    "whatsapp.message.delivered": "delivered",
    "whatsapp.message.read": "read",
    "whatsapp.message.failed": "failed",
    "whatsapp.message.not_sent": "failed",
}


def is_retryable(exc: Exception, attempts: int = 0) -> bool:
    """Lo que no llegó por culpa del servicio. Lo dudoso (pudo llegar) se repite poco."""
    if isinstance(exc, ChannelSendError) and exc.status_code is not None:
        return exc.status_code in _DEL_SERVICIO or exc.status_code >= 500
    if isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    return isinstance(exc.__cause__, httpx.TransportError) and attempts < MAX_DUDOSOS


async def _a_otros_les_llega(conn: Any, tenant_id: str, outbox_id: int) -> bool:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT 1 FROM outbox_messages WHERE tenant_id = %s AND id <> %s "
            "AND status = 'sent' AND sent_at > now() - interval '10 minutes' LIMIT 1",
            (tenant_id, outbox_id),
        )
        return await cur.fetchone() is not None


async def record_failure(
    conn: Any, *, tenant_id: str, outbox_id: int, attempts: int, error: Exception
) -> str:
    """Devuelve `retry` si queda pendiente de otro intento, o `failed`."""
    message = str(error)[:1000]
    if is_retryable(error, attempts) and (
        attempts < INTENTOS_PROPIOS or not await _a_otros_les_llega(conn, tenant_id, outbox_id)
    ):
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE outbox_messages SET attempts = attempts + 1, last_error = %s, "
                "next_attempt_at = now() + make_interval(secs => %s) "
                "WHERE tenant_id = %s AND id = %s",
                (message, RETRY_DELAYS[min(attempts, len(RETRY_DELAYS) - 1)], tenant_id, outbox_id),
            )
        return "retry"
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE outbox_messages SET status = 'failed', attempts = attempts + 1, "
            "last_error = %s WHERE tenant_id = %s AND id = %s",
            (message, tenant_id, outbox_id),
        )
    await _alert(conn, tenant_id, outbox_id, message)
    return "failed"


async def _alert(conn: Any, tenant_id: str, outbox_id: int, error: str) -> None:
    logger.error("outbound_failed", outbox_id=outbox_id, error=error[:200])
    await emit_operational_alert(
        conn,
        tenant_id=tenant_id,
        severity="warning",
        alert_type="outbound_failed",
        message="Un mensaje al cliente no se pudo enviar",
        details={"outbox_id": outbox_id, "error": error[:200]},
    )


async def expire_stale(conn: Any) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE outbox_messages SET status = 'failed', last_error = 'vencido sin enviar' "
            "WHERE status = 'pending' AND created_at < now() - make_interval(hours => %s) "
            "RETURNING id, tenant_id",
            (EXPIRE_HOURS,),
        )
        rows = await cur.fetchall()
    for row in rows:
        await _alert(conn, str(row["tenant_id"]), int(row["id"]), "vencido sin enviar")
    return len(rows)


def is_status_event(event: str, payload: dict[str, Any]) -> bool:
    """Avisos sobre mensajes NUESTROS: nunca entran como algo que dijo el cliente."""
    if event in _STATUS_EVENTS:
        return True
    message = payload.get("message")
    kapso = message.get("kapso") if isinstance(message, dict) else None
    return isinstance(kapso, dict) and kapso.get("direction") == "outbound"


def parse_status(event: str, payload: dict[str, Any]) -> tuple[str, str, str] | None:
    """(id del mensaje en WhatsApp, estado, detalle del error)."""
    message = payload.get("message")
    if not isinstance(message, dict) or not message.get("id"):
        return None
    raw = message.get("kapso")
    kapso: dict[str, Any] = raw if isinstance(raw, dict) else {}
    status = _STATUS_EVENTS.get(event) or str(kapso.get("status") or "")
    if status not in {"sent", "delivered", "read", "failed"}:
        return None
    detail = ""
    for entry in kapso.get("statuses") or []:
        for error in (entry or {}).get("errors") or []:
            detail = f"{error.get('code')}: {error.get('title') or error.get('message')}"
    return str(message["id"]), status, detail


async def apply_status(
    conn: Any, *, tenant_id: str, external_id: str, status: str, detail: str = ""
) -> None:
    """Los avisos pueden llegar repetidos o desordenados: solo se avanza."""
    if status == "sent":
        return
    async with conn.cursor() as cur:
        if status == "failed":
            await cur.execute(
                "UPDATE outbox_messages SET status = 'failed', last_error = %s "
                "WHERE tenant_id = %s AND external_message_id = %s AND status <> 'failed' "
                "AND delivered_at IS NULL AND read_at IS NULL RETURNING id",
                (detail or "rechazado por WhatsApp", tenant_id, external_id),
            )
            row = await cur.fetchone()
            if row:
                await _alert(conn, tenant_id, int(row["id"]), detail or "rechazado por WhatsApp")
            return
        read = ", read_at = COALESCE(read_at, now())" if status == "read" else ""
        await cur.execute(
            "UPDATE outbox_messages SET delivered_at = COALESCE(delivered_at, now())"
            f"{read} WHERE tenant_id = %s AND external_message_id = %s",
            (tenant_id, external_id),
        )


async def delivery_metrics(conn: Any, *, tenant_id: str) -> dict[str, int]:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
                count(*) FILTER (WHERE status = 'sent')::int AS enviados,
                count(*) FILTER (WHERE delivered_at IS NOT NULL)::int AS entregados,
                count(*) FILTER (WHERE read_at IS NOT NULL)::int AS leidos,
                count(*) FILTER (WHERE status = 'failed')::int AS fallidos,
                count(*) FILTER (WHERE status = 'pending')::int AS pendientes
            FROM outbox_messages WHERE tenant_id = %s
            """,
            (tenant_id,),
        )
        row = await cur.fetchone()
    return {name: int(value) for name, value in dict(row or {}).items()}
