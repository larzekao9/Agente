"""Capa 2/7: Escalamiento a humano (handoff) con resumen y silencio de Nova (RF-11, RF-14)."""

import json
from datetime import UTC, datetime
from typing import Any

import psycopg
from pydantic import BaseModel, Field

from nova.infra.db import tablas_plataforma
from nova.ops.auth import APPROVAL_ALLOWED_ROLES, PanelAuthorizationError
from nova.security.molestia import HORAS_DE_CORTE, es_corte, reiniciar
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


async def pausada_por_dueno(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    now: datetime | None = None,
) -> datetime | None:
    """Devuelve `hasta` si el dueño contestó desde su celular y sigue vigente la pausa."""
    if not await tablas_plataforma(conn):
        return None
    ref = now or datetime.now(UTC)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT hasta FROM pausas_dueno
            WHERE tenant_id = %s AND conversation_id = %s AND hasta > %s
            """,
            (tenant_id, conversation_id, ref),
        )
        row = await cur.fetchone()
    if row is not None:
        hasta = row.get("hasta")
        if isinstance(hasta, datetime):
            return hasta
    return None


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
    if await tablas_plataforma(conn):
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM pausas_dueno WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, conversation_id),
            )
    # Quien la devuelve le da otra oportunidad: los mensajes fuera de tema cuentan de nuevo.
    await reiniciar(conn, tenant_id=tenant_id, conversation_id=conversation_id)


HANDOFF_UNTAKEN_TIMEOUT_MINUTES = 15


async def mark_handoff_taken(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    actor_username: str = "arm_panel",
    actor_role: str = "supervisor",
) -> None:
    """Registra que una persona tomó la conversación (`atencion_tomada`) y silencia al agente."""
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
            VALUES (%s, %s, %s, 'handoff_taken', 'conversation', %s, '{}'::jsonb)
            """,
            (tenant_id, actor_username, actor_role, str(conversation_id)),
        )


# Acciones que cambian quién atiende una conversación; manda la más reciente.
HANDOFF_ACTIONS = (
    "handoff_to_human",
    "handoff_taken",
    "resume_from_handoff",
    "handoff_timeout_resume",
)
_ULTIMA_ACCION_SQL = """
    SELECT action, actor_username, details_json->>'reason' AS reason, created_at
    FROM audit_logs
    WHERE tenant_id = %s AND resource_type = 'conversation' AND resource_id = %s
      AND action = ANY(%s)
    ORDER BY created_at DESC, id DESC
    LIMIT 1
"""


class EstadoHandoff(BaseModel):
    """Quién atiende la conversación: el agente, nadie todavía (pide persona) o una persona."""

    estado: str  # agente | pide_persona | tomada
    tomada_por: str | None = None
    motivo: str | None = None
    desde: datetime | None = None  # cuándo se pidió la persona (para el tiempo de espera)


async def estado_handoff(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> EstadoHandoff:
    """Estado del pase a persona según la última acción registrada, no según `updated_at`.

    `updated_at` cambia con cada mensaje del cliente: no sirve para saber si alguien la tomó.
    """
    if await pausada_por_dueno(conn, tenant_id=tenant_id, conversation_id=conversation_id):
        return EstadoHandoff(estado="tomada", tomada_por="Celular del negocio")
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT status FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
        )
        conv = await cur.fetchone()
        if conv is None or str(conv["status"]) != "handoff":
            return EstadoHandoff(estado="agente")
        await cur.execute(
            _ULTIMA_ACCION_SQL, (tenant_id, str(conversation_id), list(HANDOFF_ACTIONS))
        )
        ultima = await cur.fetchone()
        await cur.execute(
            _ULTIMA_ACCION_SQL, (tenant_id, str(conversation_id), ["handoff_to_human"])
        )
        pedido = await cur.fetchone()
    motivo = str(pedido["reason"]) if pedido and pedido["reason"] else None
    if ultima is not None and str(ultima["action"]) == "handoff_taken":
        return EstadoHandoff(
            estado="tomada", tomada_por=str(ultima["actor_username"]), motivo=motivo
        )
    return EstadoHandoff(
        estado="pide_persona", motivo=motivo, desde=pedido["created_at"] if pedido else None
    )


async def maybe_release_stale_handoff(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int,
    timeout_minutes: int = HANDOFF_UNTAKEN_TIMEOUT_MINUTES,
    now: datetime | None = None,
) -> bool:
    """§3.2 (Opción A): si se pidió persona hace >= 15 min y nadie la tomó, Nova vuelve a ayudar.

    Una conversación tomada por una persona nunca se libera sola (D7).
    """
    estado = await estado_handoff(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    if estado.estado != "pide_persona" or estado.desde is None:
        return False
    # A quien se le cortó por molestar no se le vuelve a atender a los 15 minutos.
    if es_corte(estado.motivo):
        timeout_minutes = max(timeout_minutes, HORAS_DE_CORTE * 60)
    ahora = now or datetime.now(UTC)
    if (ahora - estado.desde).total_seconds() < timeout_minutes * 60:
        return False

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
            VALUES (
                %s, 'nova_system', 'system', 'handoff_timeout_resume',
                'conversation', %s, %s::jsonb
            )
            """,
            (
                tenant_id,
                str(conversation_id),
                json.dumps({"timeout_minutes": timeout_minutes}),
            ),
        )
    await reiniciar(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    return True
