"""Capa 2/7: Escalamiento a humano (handoff) con resumen y silencio de Nova (RF-11, RF-14).

Agente #10: el plazo se mide con relojes propios (`handoff_requested_at`, `handoff_taken_at`,
`handoff_resumed_at`), nunca con `updated_at`, que cambia con cada mensaje. Cada transición es
UNA sentencia condicional con su auditoría en la misma transacción: ante dos transiciones a la
vez (dos operadores, o toma y vencimiento), Postgres bloquea la fila, revisa la condición otra
vez y gana una sola.
"""

import json
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field

from nova.ops.auth import APPROVAL_ALLOWED_ROLES, PanelAuthorizationError
from nova.security.pii import mask_pii

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]


class HandoffSummary(BaseModel):
    """Resumen estructurado entregado al equipo humano al escalar una conversación."""

    conversation_id: int
    customer_id: int
    reason: str
    trigger: str
    active_order_code: str | None = None
    recent_messages_masked: list[str] = Field(default_factory=list)
    created_at: datetime


async def is_conversation_in_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
) -> bool:
    """Devuelve True si la conversación ya fue escalada a una persona (Nova debe callar)."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT status FROM conversations
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, conversation_id),
        )
        row = await cur.fetchone()
    return row is not None and str(row["status"]) == "handoff"


HANDOFF_UNTAKEN_TIMEOUT_MINUTES = 15
TIMEOUT_ACTOR = "nova_timeout"

HandoffDelivery = Literal["pending", "delivered", "failed", "not_configured"]
TakeOutcome = Literal["taken", "late_taken", "already_taken", "not_in_handoff"]


async def _audit(
    cur: Any,
    *,
    tenant_id: str,
    actor_username: str,
    actor_role: str,
    action: str,
    conversation_id: int,
    details: dict[str, Any] | None = None,
) -> None:
    await cur.execute(
        """
        INSERT INTO audit_logs (
            tenant_id, actor_username, actor_role, action,
            resource_type, resource_id, details_json
        )
        VALUES (%s, %s, %s, %s, 'conversation', %s, %s::jsonb)
        """,
        (
            tenant_id,
            actor_username,
            actor_role,
            action,
            str(conversation_id),
            json.dumps(details or {}),
        ),
    )


async def escalate_conversation_to_human(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    customer_id: int,
    reason: str,
    trigger: str = "customer_request",
    recent_messages: list[str] | None = None,
    active_order_code: str | None = None,
    delivery: HandoffDelivery = "delivered",
) -> HandoffSummary:
    """Pone la conversación en `handoff` y arranca el plazo. Si ya lo estaba, no lo reinicia."""
    masked_msgs = [mask_pii(m) for m in (recent_messages or [])[-10:]]
    summary = HandoffSummary(
        conversation_id=conversation_id,
        customer_id=customer_id,
        reason=reason,
        trigger=trigger,
        active_order_code=active_order_code,
        recent_messages_masked=masked_msgs,
        created_at=datetime.now(UTC),
    )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET status = 'handoff', updated_at = NOW(),
                handoff_requested_at = NOW(), handoff_taken_at = NULL, handoff_taken_by = NULL,
                handoff_resumed_at = NULL, handoff_resumed_by = NULL,
                handoff_reason = %s, handoff_delivery = %s
            WHERE tenant_id = %s AND id = %s AND status <> 'handoff'
            RETURNING id
            """,
            (reason[:200], delivery, tenant_id, conversation_id),
        )
        started = await cur.fetchone() is not None
        await _audit(
            cur,
            tenant_id=tenant_id,
            actor_username="nova_agent",
            actor_role="system",
            action="handoff_to_human" if started else "handoff_repeat",
            conversation_id=conversation_id,
            details=summary.model_dump(mode="json"),
        )
    return summary


async def record_handoff_unavailable(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int, reason: str
) -> None:
    """Pedido de persona sin destino configurado: queda anotado, sin silenciar a Nova."""
    async with conn.cursor() as cur:
        await _audit(
            cur,
            tenant_id=tenant_id,
            actor_username="nova_agent",
            actor_role="system",
            action="handoff_unavailable",
            conversation_id=conversation_id,
            details={"reason": reason[:200]},
        )


async def take_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    actor_username: str = "arm_panel",
    actor_role: str = "supervisor",
) -> TakeOutcome:
    """Un operador toma la conversación. Gana solo la primera toma.

    Una toma tardía (el plazo venció y Nova ya volvió) se acepta como nueva atención: la
    conversación vuelve a `handoff`, tomada, y Nova calla otra vez (manda la persona).
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            WITH before AS (
                SELECT id, status FROM conversations
                WHERE tenant_id = %s AND id = %s
                FOR UPDATE
            )
            UPDATE conversations c
            SET status = 'handoff', updated_at = NOW(),
                handoff_taken_at = NOW(), handoff_taken_by = %s,
                handoff_requested_at = CASE WHEN before.status = 'handoff'
                                            THEN c.handoff_requested_at ELSE NOW() END,
                handoff_resumed_at = NULL, handoff_resumed_by = NULL
            FROM before
            WHERE c.id = before.id AND c.handoff_taken_at IS NULL
              AND (c.status = 'handoff'
                   OR (c.status = 'open' AND c.handoff_resumed_by = %s))
            RETURNING before.status AS previous
            """,
            (tenant_id, conversation_id, actor_username[:120], TIMEOUT_ACTOR),
        )
        row = await cur.fetchone()
        if row is None:
            await cur.execute(
                "SELECT status FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conversation_id),
            )
            current = await cur.fetchone()
            outcome: TakeOutcome = (
                "already_taken"
                if current is not None and str(current["status"]) == "handoff"
                else "not_in_handoff"
            )
        else:
            outcome = "taken" if str(row["previous"]) == "handoff" else "late_taken"
        await _audit(
            cur,
            tenant_id=tenant_id,
            actor_username=actor_username,
            actor_role=actor_role,
            action=(
                "handoff_taken" if outcome in ("taken", "late_taken") else "handoff_take_rejected"
            ),
            conversation_id=conversation_id,
            details={"outcome": outcome},
        )
    return outcome


async def mark_handoff_taken(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    actor_username: str = "arm_panel",
    actor_role: str = "supervisor",
) -> None:
    """Compatibilidad: usar `take_handoff`, que dice si la toma ganó."""
    await take_handoff(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        actor_username=actor_username,
        actor_role=actor_role,
    )


async def resume_conversation_from_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    actor_username: str,
    actor_role: str,
) -> bool:
    """Una persona autorizada devuelve la conversación a Nova. False si no estaba en handoff."""
    if actor_role not in APPROVAL_ALLOWED_ROLES:
        raise PanelAuthorizationError(
            f"El rol '{actor_role}' no puede reactivar una conversación en handoff"
        )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET status = 'open', updated_at = NOW(),
                handoff_resumed_at = NOW(), handoff_resumed_by = %s
            WHERE tenant_id = %s AND id = %s AND status = 'handoff'
            RETURNING id
            """,
            (actor_username[:120], tenant_id, conversation_id),
        )
        resumed = await cur.fetchone() is not None
        await _audit(
            cur,
            tenant_id=tenant_id,
            actor_username=actor_username,
            actor_role=actor_role,
            action="resume_from_handoff" if resumed else "resume_from_handoff_noop",
            conversation_id=conversation_id,
        )
    return resumed


async def maybe_release_stale_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    timeout_minutes: int = HANDOFF_UNTAKEN_TIMEOUT_MINUTES,
) -> bool:
    """§3.2 (Opción A): si pasaron >= 15 min desde la SOLICITUD y nadie la tomó, Nova vuelve.

    Se revisa cuando el cliente vuelve a escribir. Toma y vencimiento son excluyentes: la
    condición `handoff_taken_at IS NULL` se evalúa con la fila bloqueada.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET status = 'open', updated_at = NOW(),
                handoff_resumed_at = NOW(), handoff_resumed_by = %s
            WHERE tenant_id = %s AND id = %s AND status = 'handoff'
              AND handoff_taken_at IS NULL
              AND handoff_requested_at <= NOW() - make_interval(mins => %s)
            RETURNING id
            """,
            (TIMEOUT_ACTOR, tenant_id, conversation_id, timeout_minutes),
        )
        if await cur.fetchone() is None:
            return False
        await _audit(
            cur,
            tenant_id=tenant_id,
            actor_username="nova_system",
            actor_role="system",
            action="handoff_timeout_resume",
            conversation_id=conversation_id,
            details={"timeout_minutes": timeout_minutes},
        )
    return True


async def set_handoff_delivery(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int, delivery: HandoffDelivery
) -> None:
    """Anota qué pasó con el aviso al destino humano de un handoff en curso."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations SET handoff_delivery = %s
            WHERE tenant_id = %s AND id = %s AND status = 'handoff'
            """,
            (delivery, tenant_id, conversation_id),
        )
