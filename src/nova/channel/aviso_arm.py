"""Aviso al ARM de cómo va cada conversación, para la bandeja del panel (G-B5, D9, D10).

El aviso nunca bloquea ni rompe un turno: se lanza en segundo plano y, si falla, solo se registra.
La vista previa se enmascara y se corta en el cliente del ARM (`notify_conversation`).
"""

import asyncio
import contextlib
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any

import psycopg
import structlog

from nova.config import get_settings
from nova.security.handoff import estado_handoff
from nova.security.molestia import es_corte

logger = structlog.get_logger(__name__)

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]

# Referencias a las tareas en curso: sin ellas Python puede descartarlas antes de terminar.
_TAREAS: set[asyncio.Task[None]] = set()

_ULTIMO_MENSAJE_SQL = """
    SELECT autor, cuerpo, momento FROM (
        SELECT 'cliente' AS autor,
               COALESCE(NULLIF(text_body, ''), '[' || message_type || ']') AS cuerpo,
               received_at AS momento, id
        FROM inbox_messages
        WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
        UNION ALL
        SELECT CASE author_role WHEN 'human' THEN 'persona'
                                WHEN 'system' THEN 'sistema'
                                ELSE 'agente' END,
               COALESCE(payload_json->>'text', payload_json->>'body_text',
                        payload_json->>'caption', '[' || delivery_mode || ']'),
               created_at, id
        FROM outbox_messages
        WHERE tenant_id = %(tenant)s AND conversation_id = %(conv)s
    ) u
    ORDER BY momento DESC, id DESC
    LIMIT 1
"""


async def datos_para_aviso(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int
) -> dict[str, Any]:
    """Estado real del pase a persona y último mensaje, leídos de la base (no del turno)."""
    estado = await estado_handoff(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    async with conn.cursor() as cur:
        await cur.execute(_ULTIMO_MENSAJE_SQL, {"tenant": tenant_id, "conv": conversation_id})
        ultimo = await cur.fetchone()
        await cur.execute(
            """
            SELECT cu.display_name FROM conversations c
            JOIN customers cu ON cu.id = c.customer_id
            WHERE c.tenant_id = %s AND c.id = %s
            """,
            (tenant_id, conversation_id),
        )
        cliente = await cur.fetchone()
    momento = ultimo["momento"] if ultimo else None
    return {
        "estado": estado.estado,
        "tomada_por": estado.tomada_por,
        "motivo": estado.motivo,
        # Cortada por molestar: nadie tiene que atenderla, no se avisa como «pide persona».
        "pide_persona": estado.estado == "pide_persona" and not es_corte(estado.motivo),
        "ultimo_autor": str(ultimo["autor"]) if ultimo else "sistema",
        "vista_previa": str(ultimo["cuerpo"] or "") if ultimo else "",
        "ultimo_en": (momento or datetime.now(UTC)).isoformat(),
        "nombre": (str(cliente["display_name"]) if cliente and cliente["display_name"] else None),
    }


async def leer_aviso_sin_riesgo(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int
) -> dict[str, Any] | None:
    """Lee el aviso DESPUÉS del commit; si algo falla, deshace y sigue sin aviso (D10)."""
    try:
        datos = await datos_para_aviso(conn, tenant_id=tenant_id, conversation_id=conversation_id)
        await conn.commit()
        return datos
    except Exception as exc:  # noqa: BLE001 - el aviso nunca rompe el turno
        logger.warning("arm_notify_read_failed", error=str(exc)[:200])
        with contextlib.suppress(Exception):
            await conn.rollback()
        return None


def lanzar(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Lanza una tarea en segundo plano y guarda su referencia hasta que termine."""
    tarea = asyncio.create_task(coro)
    _TAREAS.add(tarea)
    tarea.add_done_callback(_TAREAS.discard)
    return tarea


def avisar_en_segundo_plano(
    arm: Any,
    *,
    tenant_id: str,
    conversation_id: int,
    resource_id: str,
    datos: dict[str, Any],
) -> asyncio.Task[None] | None:
    """Manda el resumen al ARM sin esperar; nunca lanza excepción al que llama."""
    notify = getattr(arm, "notify_conversation", None)
    if notify is None or not resource_id or not get_settings().arm_avisar_bandeja:
        return None

    async def _avisar() -> None:
        try:
            await notify(
                tenant_id=tenant_id,
                conversacion_id=str(conversation_id),
                resource_id=resource_id,
                nombre=datos.get("nombre"),
                estado=datos["estado"],
                ultimo_autor=datos["ultimo_autor"],
                vista_previa=datos["vista_previa"],
                ultimo_en=datos["ultimo_en"],
                pide_persona=bool(datos["pide_persona"]),
                motivo=datos.get("motivo"),
                tomada_por=datos.get("tomada_por"),
            )
        except Exception as exc:  # noqa: BLE001 - D10: el aviso nunca rompe nada
            logger.warning("arm_notify_bg_failed", error=str(exc)[:200])

    return lanzar(_avisar())
