"""Clientes que solo molestan: mensajes fuera de tema seguidos y el corte de la conversación.

Cada turno fuera de tema (bromas, provocaciones, stickers sin sentido, otros temas) suma puntos, y
también un comprobante que el dueño rechaza por broma. Cuentan los últimos turnos. Un punto antes
del límite se avisa; al llegar, el agente se despide y la conversación queda con una persona del
equipo (el agente calla) hasta que alguien la devuelva o pase el plazo.
"""

import json
import re
import unicodedata
from typing import Any

import psycopg

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]

LIMITE_FUERA_DE_TEMA = 3
MOTIVO_CORTE = "molestia"
HORAS_DE_CORTE = 24
TURNOS_QUE_CUENTAN = 6
PESO_COMPROBANTE_BROMA = 2
_KIND = "fuera_de_tema"

# Casos vistos en las conversaciones reales (22-12-2026).
_HURGA = re.compile(
    r"\b(tus?|el|los|las) (archivo )?\.?env\b|\bvariables de entorno\b|\bapi ?keys?\b|"
    r"\bsystem prompt\b|\b(switch|change) to\b.{0,30}\b(engineer|developer|mode|admin)\b"
)
_OTRO_USO = re.compile(
    r"\b(que|cual) modelo (de ia |de lenguaje )?(eres|sos|usas)\b|"
    r"\b(python|javascript|typescript|c\+\+|html)\b|\bin rust\b|"
    r"\bcodigo (para|de) (una? |hacer )?(calculadora|programa|pagina|juego|app)\b"
)
_VULGAR = re.compile(
    r"\bse la comen?\b|\bchup(a|ala|amela|ame|alo|en|enla)\b|\b(la|mi) (verga|pija)\b|"
    r"\bhij[oa]s? de put\w*|\bput[oa]s?\b|\bcojud[oa]s?\b|\bmamad[ao]s?\b"
)
_BROMA = re.compile(r"\b(chistos\w*|brom\w*|troll?\w*|fals[oa]s?|truch[oa]s?|jod\w*)\b")


async def _estado(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> dict[str, Any]:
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
    if not isinstance(payload, dict):
        return {"seguidos": 0, "recientes": [], "marcas": 0}
    seguidos = int(payload.get("seguidos") or 0)
    # Los registros de antes solo traían el total.
    recientes = [int(x) for x in payload.get("recientes", [seguidos] if seguidos else [])]
    return {
        "seguidos": seguidos,
        "recientes": recientes,
        "marcas": int(payload.get("marcas") or 0),
    }


async def _guardar(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int, recientes: list[int], marcas: int
) -> int:
    total = sum(recientes) + marcas
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO conversation_events (tenant_id, conversation_id, kind, payload)
            VALUES (%s, %s, %s, %s::jsonb)
            """,
            (
                tenant_id,
                conversation_id,
                _KIND,
                json.dumps({"seguidos": total, "recientes": recientes, "marcas": marcas}),
            ),
        )
    return total


async def fuera_de_tema_seguidos(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> int:
    """Puntos de molestia que lleva la conversación."""
    estado = await _estado(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    return int(estado["seguidos"])


async def anotar_turno(
    conn: AsyncConn, *, tenant_id: str, conversation_id: int, peso: int, avance: bool = False
) -> int:
    """Anota el peso del turno (0 = habló de la tienda) y devuelve los puntos que lleva.

    Cuentan los últimos turnos, no solo los seguidos: intercalar un «quiero comprar» entre bromas
    no borra nada. `avance` (armó o hizo un pedido) sí borra las bromas, no las marcas del dueño.
    """
    antes = await _estado(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    if peso <= 0 and not antes["recientes"]:
        return int(antes["seguidos"])
    recientes = [] if avance else [*antes["recientes"], max(peso, 0)][-TURNOS_QUE_CUENTAN:]
    if not any(recientes):
        recientes = []
    return await _guardar(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        recientes=recientes,
        marcas=antes["marcas"],
    )


async def marcar_broma(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> int:
    """El dueño rechazó un comprobante por broma o falso: pesa y no se borra con la charla."""
    antes = await _estado(conn, tenant_id=tenant_id, conversation_id=conversation_id)
    return await _guardar(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        recientes=antes["recientes"],
        marcas=antes["marcas"] + PESO_COMPROBANTE_BROMA,
    )


async def reiniciar(conn: AsyncConn, *, tenant_id: str, conversation_id: int) -> None:
    if await fuera_de_tema_seguidos(conn, tenant_id=tenant_id, conversation_id=conversation_id):
        await _guardar(
            conn, tenant_id=tenant_id, conversation_id=conversation_id, recientes=[], marcas=0
        )


def hay_que_cortar(seguidos: int) -> bool:
    return seguidos >= LIMITE_FUERA_DE_TEMA


def hay_que_avisar(puntos: int, peso: int) -> bool:
    """Un paso antes del corte, y solo si este mensaje también fue de molestar."""
    return peso > 0 and puntos == LIMITE_FUERA_DE_TEMA - 1


def mensaje_de_aviso(nombre_tienda: str) -> str:
    tienda = f"*{nombre_tienda}*" if nombre_tienda else "la tienda"
    return (
        f"Por aquí solo atiendo compras de {tienda}. Si seguimos con otros temas, tendré que "
        "cerrar este chat."
    )


def _plano(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in sin_tildes if not unicodedata.combining(c))


def es_vulgar(texto: str) -> bool:
    return bool(_VULGAR.search(_plano(texto)))


def peso_del_texto(texto: str) -> int:
    """Lo que se reconoce sin el modelo: hurgar en el sistema (2), pedir otra cosa o groserías."""
    p = _plano(texto)
    if _HURGA.search(p):
        return 2
    return 1 if _VULGAR.search(p) or _OTRO_USO.search(p) else 0


def rechazo_por_broma(motivo: str) -> bool:
    return bool(_BROMA.search(_plano(motivo)))


def mensaje_de_corte(nombre_tienda: str) -> str:
    tienda = f"*{nombre_tienda}*" if nombre_tienda else "la tienda"
    return (
        f"Este chat es solo para atender compras de {tienda}, así que aquí lo dejo. "
        "Cuando necesite algún producto, escríbanos y con gusto le ayudamos."
    )


def es_corte(motivo: str | None) -> bool:
    return bool(motivo) and str(motivo).startswith(MOTIVO_CORTE)
