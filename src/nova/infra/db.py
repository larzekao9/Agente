"""Capa 6: Conexión a PostgreSQL + pgvector."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row

from nova.config import Settings, get_settings


@asynccontextmanager
async def get_db_connection(
    settings: Settings | None = None,
    *,
    register_pgvector: bool = True,
) -> AsyncIterator[psycopg.AsyncConnection[dict[str, object]]]:
    """Abre una conexión asíncrona a PostgreSQL con soporte pgvector."""
    cfg = settings or get_settings()
    conn = await psycopg.AsyncConnection.connect(
        cfg.database_url,
        row_factory=dict_row,
    )
    try:
        if register_pgvector:
            await register_vector_async(conn)
        yield conn
    finally:
        await conn.close()


async def check_pgvector(settings: Settings | None = None) -> str:
    """Ejecuta SELECT '[1,2,3]'::vector para verificar la extensión pgvector."""
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("SELECT '[1,2,3]'::vector::text AS vec")
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError("No se obtuvo resultado al verificar pgvector")
        return str(row["vec"])
