"""Capa 2/7: Escalamiento a humano (handoff) con resumen y silencio de Nova (RF-11, RF-14)."""

import json
from datetime import UTC, datetime
from typing import Any

import psycopg
from pydantic import BaseModel, Field

from nova.execution.payments_service import APPROVAL_ALLOWED_ROLES, PanelAuthorizationError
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
) -> HandoffSummary:
    """Marca la conversación en estado 'handoff' y registra resumen enmascarado en auditoría."""
    masked_msgs = [mask_pii(m) for m in (recent_messages or [])[-10:]]
    now = datetime.now(UTC)

    summary = HandoffSummary(
        conversation_id=conversation_id,
        customer_id=customer_id,
        reason=reason,
        trigger=trigger,
        active_order_code=active_order_code,
        recent_messages_masked=masked_msgs,
        created_at=now,
    )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET status = 'handoff', updated_at = NOW()
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, conversation_id),
        )
        await cur.execute(
            """
            INSERT INTO audit_logs (
                tenant_id, actor_username, actor_role, action,
                resource_type, resource_id, details_json
            )
            VALUES (%s, 'nova_agent', 'system', 'handoff_to_human', 'conversation', %s, %s::jsonb)
            """,
            (
                tenant_id,
                str(conversation_id),
                json.dumps(summary.model_dump(mode="json")),
            ),
        )

    return summary


async def resume_conversation_from_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    actor_username: str,
    actor_role: str,
) -> None:
    """Permite que una persona autorizada devuelva la conversación de 'handoff' a 'open'."""
    if actor_role not in APPROVAL_ALLOWED_ROLES:
        raise PanelAuthorizationError(
            f"El rol '{actor_role}' no puede reactivar una conversación en handoff"
        )

    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE conversations
            SET status = 'open', updated_at = NOW()
            WHERE tenant_id = %s AND id = %s AND status = 'handoff'
            """,
            (tenant_id, conversation_id),
        )
        await cur.execute(
            """
            INSERT INTO audit_logs (
                tenant_id, actor_username, actor_role, action,
                resource_type, resource_id, details_json
            )
            VALUES (%s, %s, %s, 'resume_from_handoff', 'conversation', %s, '{}'::jsonb)
            """,
            (tenant_id, actor_username, actor_role, str(conversation_id)),
        )
