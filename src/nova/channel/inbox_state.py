"""Inbox durable (Agente #9): intentos, lease, reintentos y fallos permanentes.

Un turno sigue siendo UNA transacción (memoria, checkpoint, outbox e inbox juntos). Lo que se
guarda aparte, en transacciones cortas y confirmadas, es el registro del intento: así una caída
deja rastro (intentos contados, lease visible) y un mensaje que siempre falla termina como
fallo permanente en vez de reintentarse sin fin.

Exclusión: el bloqueo por conversación de Postgres (`turn_lock`). Si el proceso muere o se
cuelga, Postgres corta la sesión (`idle_in_transaction_session_timeout`) y lo libera.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Literal

import structlog
from pydantic import ValidationError

from nova.infra.integration_errors import IntegrationError, RetryDisposition
from nova.ops.observability import emit_operational_alert
from nova.orchestration.turn_fence import advance_generation, owns_generation
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from nova.security.handoff import escalate_conversation_to_human

logger = structlog.get_logger(__name__)

# Espera antes de cada reintento (segundos), según el intento que falló.
RETRY_DELAYS = (10, 30, 120, 600, 1800)
FAILURE_REASON = "processing_failed"

AttemptStatus = Literal["claimed", "busy", "not_ready", "empty", "exhausted"]


@dataclass
class Attempt:
    status: AttemptStatus
    message_ids: list[int] = field(default_factory=list)
    attempts: int = 0
    generation: int = 0


def classify_error(exc: BaseException) -> RetryDisposition:
    """Preservar la disposición del adaptador; solo retry permite repetir el turno."""
    if isinstance(exc, IntegrationError):
        return exc.disposition
    if isinstance(exc, ValidationError):
        return "permanent"
    return "retry"


def error_code(exc: BaseException) -> str:
    """Clase del error, sin el texto (puede traer datos del cliente)."""
    name = type(exc).__name__
    return name[:120]


def retry_delay(attempts: int) -> float:
    base = RETRY_DELAYS[min(max(attempts, 1), len(RETRY_DELAYS)) - 1]
    return float(base) * random.uniform(0.8, 1.2)  # noqa: S311 - solo reparte reintentos


async def register_attempt(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    lease_seconds: float,
    max_attempts: int,
    wait: bool = True,
) -> Attempt:
    """Toma los mensajes de la conversación para un intento. Se confirma enseguida.

    `busy`: otro proceso tiene la conversación. `not_ready`: espera de reintento en curso.
    `exhausted`: el intento superaría el máximo (por ejemplo, el proceso cayó varias veces).
    Con `wait` (camino del webhook) se espera a que termine el turno en curso, como antes; el
    worker no espera: salta la conversación y sigue con otra.
    """
    if not await acquire_conversation_turn_lock(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, wait=wait
    ):
        return Attempt("busy")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
              bool_or(status = 'processing' AND lease_expires_at > now()) AS busy,
              bool_or(status = 'pending' AND next_attempt_at > now()) AS waiting
            FROM inbox_messages
            WHERE tenant_id = %s AND conversation_id = %s AND status IN ('pending', 'processing')
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
        if row and row["busy"]:
            return Attempt("busy")
        if row and row["waiting"]:
            return Attempt("not_ready")
        await cur.execute(
            """
            UPDATE inbox_messages
            SET status = 'processing', attempts = attempts + 1, next_attempt_at = NULL,
                lease_expires_at = now() + make_interval(secs => %s)
            WHERE tenant_id = %s AND conversation_id = %s AND status IN ('pending', 'processing')
            RETURNING id, attempts
            """,
            (lease_seconds, tenant_id, conversation_id),
        )
        rows = await cur.fetchall()
    if not rows:
        return Attempt("empty")
    ids = sorted(int(r["id"]) for r in rows)
    attempts = max(int(r["attempts"]) for r in rows)
    status: AttemptStatus = "exhausted" if attempts > max_attempts else "claimed"
    generation = await advance_generation(
        conn, tenant_id=tenant_id, conversation_id=conversation_id
    )
    return Attempt(status, ids, attempts, generation)


async def record_failure(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    error: BaseException,
    max_attempts: int,
    human_available: bool = True,
    generation: int | None = None,
) -> Literal["retry", "failed", "stale"]:
    """Tras un turno fallido: reintento con espera o fallo permanente + persona + alerta."""
    if generation is not None and not await owns_generation(
        conn, tenant_id=tenant_id, conversation_id=conversation_id, generation=generation
    ):
        return "stale"
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, attempts FROM inbox_messages
            WHERE tenant_id = %s AND conversation_id = %s AND status = 'processing'
            """,
            (tenant_id, conversation_id),
        )
        rows = await cur.fetchall()
    if not rows:
        return "retry"
    ids = [int(r["id"]) for r in rows]
    attempts = max(int(r["attempts"]) for r in rows)
    code = error_code(error)
    if classify_error(error) == "retry" and attempts < max_attempts:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE inbox_messages
                SET status = 'pending', lease_expires_at = NULL, last_error_code = %s,
                    next_attempt_at = now() + make_interval(secs => %s)
                WHERE tenant_id = %s AND id = ANY(%s) AND status = 'processing'
                """,
                (code, retry_delay(attempts), tenant_id, ids),
            )
        logger.warning(
            "inbox_turn_retry",
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            inbox_ids=ids,
            attempt=attempts,
            error=code,
        )
        return "retry"
    await mark_failed(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        code=code,
        human_available=human_available,
    )
    return "failed"


async def mark_failed(
    conn: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    code: str,
    human_available: bool = True,
) -> bool:
    """Marca el mensaje como fallido. Devuelve True si la conversación pasó a una persona.

    Sin destino humano (Agente #10, decisión 3) no se silencia a Nova: solo queda la alerta.
    El aviso real al destino lo hace quien llama, después de confirmar esta transacción.
    """
    """Fallo permanente: el mensaje no se vuelve a intentar y una persona toma la conversación."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE inbox_messages
            SET status = 'failed', failed_at = now(), lease_expires_at = NULL,
                next_attempt_at = NULL, last_error_code = %s
            WHERE tenant_id = %s AND conversation_id = %s AND status = 'processing'
            RETURNING id, attempts
            """,
            (code, tenant_id, conversation_id),
        )
        rows = await cur.fetchall()
        await cur.execute(
            "SELECT customer_id FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
        )
        conv = await cur.fetchone()
    ids = [int(r["id"]) for r in rows]
    logger.error(
        "inbox_turn_failed",
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        inbox_ids=ids,
        attempts=max((int(r["attempts"]) for r in rows), default=0),
        error=code,
    )
    escalated = conv is not None and human_available
    if escalated and conv is not None:
        await escalate_conversation_to_human(
            conn,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            customer_id=int(conv["customer_id"]),
            reason=FAILURE_REASON,
            trigger="inbox_worker",
            delivery="pending",
        )
    await emit_operational_alert(
        conn,
        tenant_id=tenant_id,
        severity="critical",
        alert_type="inbox_failed",
        message=(
            "Un mensaje del cliente no se pudo procesar; la conversación pasó a una persona"
            if escalated
            else "Un mensaje del cliente no se pudo procesar y no hay destino humano: "
            "Nova sigue atendiendo los mensajes nuevos"
        ),
        details={
            "conversation_id": conversation_id,
            "inbox_ids": ids,
            "error": code,
            "handoff": escalated,
        },
    )
    return escalated


async def ready_conversations(
    conn: Any, *, quiet_seconds: float, limit: int
) -> list[tuple[str, int]]:
    """Conversaciones con algo que atender: pendientes listos o leases vencidos.

    Una conversación con un reintento en espera no avanza: así se conserva el orden.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT tenant_id, conversation_id
            FROM inbox_messages
            WHERE status IN ('pending', 'processing')
            GROUP BY tenant_id, conversation_id
            HAVING bool_and(
                     (status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= now()))
                     OR (status = 'processing'
                         AND COALESCE(lease_expires_at, '-infinity') <= now()))
               AND max(created_at) <= now() - make_interval(secs => %s)
            ORDER BY min(received_at) ASC
            LIMIT %s
            """,
            (quiet_seconds, limit),
        )
        rows = await cur.fetchall()
    return [(str(r["tenant_id"]), int(r["conversation_id"])) for r in rows]


async def inbox_metrics(conn: Any, *, tenant_id: str) -> dict[str, float | int]:
    """Salud del inbox, sin datos del cliente."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT
              count(*) FILTER (WHERE status = 'pending')::int AS pendientes,
              count(*) FILTER (WHERE status = 'processing')::int AS en_proceso,
              count(*) FILTER (WHERE status = 'processing' AND lease_expires_at <= now())::int
                AS leases_vencidos,
              count(*) FILTER (WHERE status = 'failed')::int AS fallidos,
              count(*) FILTER (WHERE status IN ('pending', 'processing') AND attempts > 0)::int
                AS en_reintento,
              COALESCE(max(attempts) FILTER (WHERE status IN ('pending', 'processing')), 0)::int
                AS max_intentos,
              COALESCE(EXTRACT(EPOCH FROM now() - min(received_at)
                FILTER (WHERE status IN ('pending', 'processing'))), 0)::float AS antiguedad_seg
            FROM inbox_messages WHERE tenant_id = %s
            """,
            (tenant_id,),
        )
        row = await cur.fetchone()
    return dict(row or {})
