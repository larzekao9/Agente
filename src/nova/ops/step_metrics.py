"""Resumen de tiempos y fallos por parte del turno (últimos 7 días)."""

from typing import Any


async def step_metrics(conn: Any, *, tenant_id: str) -> list[dict[str, Any]]:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT s->>'tipo' AS tipo, s->>'nombre' AS nombre,
                   count(*)::int AS veces,
                   round(avg((s->>'ms')::int))::int AS ms_medio,
                   round(percentile_cont(0.95)
                         WITHIN GROUP (ORDER BY (s->>'ms')::int))::int AS ms_p95,
                   count(*) FILTER (WHERE s->>'ok' = 'false')::int AS fallos,
                   coalesce(sum((s->>'intentos')::int - 1), 0)::int AS reintentos,
                   coalesce(sum((s->>'tokens_entrada')::int), 0)::int AS tokens_entrada,
                   coalesce(sum((s->>'tokens_salida')::int), 0)::int AS tokens_salida
            FROM turn_traces t, jsonb_array_elements(t.steps_json) AS s
            WHERE t.tenant_id = %s AND t.created_at > now() - interval '7 days'
            GROUP BY 1, 2 ORDER BY 1, 4 DESC
            """,
            (tenant_id,),
        )
        return [dict(row) for row in await cur.fetchall()]
