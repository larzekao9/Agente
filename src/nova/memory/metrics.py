"""Cifras de la memoria de un negocio. Salen de lo guardado; ninguna la calcula el modelo.

Si el agente retoma el tema correcto no se puede saber en producción: eso lo mide
`scripts/eval_memory.py` con conversaciones etiquetadas.
"""

from __future__ import annotations

from typing import Any

_COUNTS = {
    "temas_abiertos": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND kind = 'tema_abierto'",
    "temas_retomados": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND kind = 'tema_retomado'",
    "temas_en_pausa": "SELECT count(*) FROM conversation_topics "
    "WHERE tenant_id = %(t)s AND status = 'en_pausa'",
    "temas_completados": "SELECT count(*) FROM conversation_topics "
    "WHERE tenant_id = %(t)s AND status = 'completado'",
    "temas_cancelados": "SELECT count(*) FROM conversation_topics "
    "WHERE tenant_id = %(t)s AND status = 'cancelado'",
    "aclaraciones_pedidas": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND (kind = 'aclaracion_tema' "
    "OR (kind = 'pregunta' AND payload->>'tipo' = 'elegir_opcion'))",
    # Volver a preguntar cómo lo recibe cuando ya lo había dicho.
    "preguntas_repetidas": "SELECT count(*) FROM pending_questions q "
    "WHERE q.tenant_id = %(t)s AND q.kind = 'entrega' AND EXISTS ("
    "SELECT 1 FROM topic_decisions d WHERE d.tenant_id = q.tenant_id "
    "AND d.topic_id = q.topic_id AND d.field = 'entrega' AND d.created_at < q.created_at)",
    "pases_a_persona": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND kind = 'pase_a_persona'",
    "consultas_al_arm": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND kind = 'consulta_arm'",
    "consultas_evitadas": "SELECT COALESCE(sum(hits), 0) FROM arm_cache WHERE tenant_id = %(t)s",
    "frenados_por_limite": "SELECT count(*) FROM conversation_events "
    "WHERE tenant_id = %(t)s AND kind = 'limite_mensajes'",
    "borrados_a_pedido": "SELECT count(*) FROM audit_logs "
    "WHERE tenant_id = %(t)s AND action = 'erase_customer_memory'",
}


async def memory_metrics(conn: Any, *, tenant_id: str) -> dict[str, int]:
    """Los temas y eventos vencen con la retención: las cifras son de ese periodo."""
    columns = ", ".join(f"({query}) AS {name}" for name, query in _COUNTS.items())
    async with conn.cursor() as cur:
        await cur.execute(f"SELECT {columns}", {"t": tenant_id})
        row = await cur.fetchone()
    return {name: int(value) for name, value in dict(row or {}).items()}
