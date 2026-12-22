"""Clientes que solo molestan: mensajes fuera de tema seguidos y el corte de la conversación.

Cada turno fuera de tema (bromas, provocaciones, stickers sin sentido, otros temas) suma; uno
que habla de la tienda vuelve a cero. Al llegar al límite el agente se despide y la conversación
queda con una persona del equipo (el agente calla) hasta que alguien la devuelva o pase el plazo.
"""

import json
from typing import Any

import psycopg

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]

LIMITE_FUERA_DE_TEMA = 3
MOTIVO_CORTE = "molestia"
HORAS_DE_CORTE = 24
_KIND = "fuera_de_tema"


async def fuera_de_tema_seguidos(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT payload FROM conversation_events
            WHERE tenant_id = %s AND conversation_id = %s AND kind = %s
            ORDER BY id DESC LIMIT 1
            """,
            (tenant_id, conversation_id, _KIND),
        )
        row = await cur.fetchone()
    payload = row.get("payload") if isinstance(row, dict) else None
    return int((payload or {}).get("seguidos") or 0) if isinstance(payload, dict) else 0


async def anotar_turno(conn: AsyncConn, *, tenant_id: str, conversation_id: int, peso: int) -> int:
    """Suma `peso` (0 = el cliente habló de la tienda: vuelve a cero). Devuelve el total."""
    antes = await fuera_de_tema_seguidos(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    ahora = antes + peso if peso > 0 else 0
    if ahora != antes:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO conversation_events (tenant_id, conversation_id, kind, payload)
                VALUES (%s, %s, %s, %s::jsonb)
                """,
                (tenant_id, conversation_id, _KIND, json.dumps({"seguidos": ahora})),
            )
    return ahora


def hay_que_cortar(seguidos: int) -> bool:
    return seguidos >= LIMITE_FUERA_DE_TEMA


def mensaje_de_corte(nombre_tienda: str) -> str:
    tienda = f"*{nombre_tienda}*" if nombre_tienda else "la tienda"
    return (
        f"Este chat es solo para atender compras de {tienda}, así que aquí lo dejo. "
        "Cuando necesite algún producto, escríbanos y con gusto le ayudamos."
    )


def es_corte(motivo: str | None) -> bool:
    return bool(motivo) and str(motivo).startswith(MOTIVO_CORTE)
