"""Guardar lo que escribe el cliente, llegue por el webhook o recuperado del historial."""

from __future__ import annotations

from typing import Any

from nova.channel import repository
from nova.channel.models import NormalizedMessage


async def guardar_entrantes(
    conn: repository.AsyncConn,
    messages: list[NormalizedMessage],
    *,
    tenant_id: str,
    payload: dict[str, Any],
) -> tuple[list[int], list[int]]:
    """(ids guardados, conversaciones).

    El mismo mensaje de WhatsApp nunca entra dos veces, venga por donde venga.
    """
    guardados: list[int] = []
    conversaciones: list[int] = []
    ya_estan = await repository.known_inbound_ids(
        conn, tenant_id=tenant_id, external_ids=[m.external_message_id for m in messages]
    )
    nuevos = [m for m in messages if m.external_message_id not in ya_estan]
    if nuevos:
        await repository.bloquear_identidades(
            conn, tenant_id=tenant_id, identities=[m.identity for m in nuevos]
        )
    for msg in nuevos:
        customer_id = await repository.upsert_customer(
            conn, tenant_id=tenant_id, identity=msg.identity
        )
        conversation_id = await repository.upsert_conversation(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            channel=msg.channel,
            external_conversation_id=msg.conversation_id,
            last_inbound_at=msg.received_at,
        )
        guardados.append(
            await repository.insert_inbox_message(
                conn,
                message=msg,
                conversation_db_id=conversation_id,
                customer_db_id=customer_id,
                raw_payload=payload,
            )
        )
        if conversation_id not in conversaciones:
            conversaciones.append(conversation_id)
    return guardados, conversaciones
