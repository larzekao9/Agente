"""Capa 4/6: Bloqueo de un turno a la vez por conversación usando advisory locks de PostgreSQL."""

import hashlib
from typing import Any

import psycopg

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]


def conversation_lock_key(tenant_id: str, conversation_id: int | str) -> int:
    """Genera una clave entera de 63 bits determinista para pg_advisory_xact_lock."""
    raw = f"nova:turn:{tenant_id}:{conversation_id}".encode()
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False) & 0x7FFF_FFFF_FFFF_FFFF


async def acquire_conversation_turn_lock(
    conn: AsyncConn,
    *,
    tenant_id: str,
    conversation_id: int | str,
    wait: bool = True,
) -> bool:
    """Adquiere un bloqueo transaccional exclusivo para la conversación del cliente.

    - Con wait=True (por defecto): espera hasta que el turno en curso termine.
    - Con wait=False: devuelve False de inmediato si ya hay un turno activo para ese cliente.
    El bloqueo se libera automáticamente al hacer commit o rollback de la transacción.
    """
    lock_key = conversation_lock_key(tenant_id, conversation_id)
    async with conn.cursor() as cur:
        if wait:
            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            return True
        await cur.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (lock_key,))
        row = await cur.fetchone()
        return bool(row and row["acquired"])
