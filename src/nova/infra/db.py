"""Capa 6: Conexión a PostgreSQL + pgvector."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from nova.config import Settings, get_settings

Conexion = psycopg.AsyncConnection[dict[str, object]]
# Abierto solo por el servicio (`main.py`). Las pruebas y los comandos sueltos conectan directo.
_pool: AsyncConnectionPool[Conexion] | None = None
# Recuerda solo el resultado positivo por base (host, port, dbname) para no reconsultar to_regclass.
_TABLAS_PLATAFORMA_OK: set[tuple[str, int, str]] = set()


def _clave_base(conn: object) -> tuple[str, int, str] | None:
    info = getattr(conn, "info", None)
    if info is None:
        return None
    try:
        return (str(info.host), int(info.port), str(info.dbname))
    except Exception:  # noqa: BLE001
        return None


async def tablas_plataforma(conn: object) -> bool:
    """True si existen las tablas de la migración 017 sin anular la transacción abierta."""
    clave = _clave_base(conn)
    if clave is not None and clave in _TABLAS_PLATAFORMA_OK:
        return True
    async with conn.cursor() as cur:  # type: ignore[attr-defined]
        await cur.execute(
            "SELECT to_regclass('pausas_dueno') IS NOT NULL "
            "AND to_regclass('identidad_arm') IS NOT NULL AS ok"
        )
        row = await cur.fetchone()
    ok = bool(row and row.get("ok"))
    if ok and clave is not None:
        _TABLAS_PLATAFORMA_OK.add(clave)
    return ok


async def abrir_pool(settings: Settings) -> None:
    """Conexiones compartidas y con tope: el agente nunca agota las de PostgreSQL."""
    global _pool
    pool: AsyncConnectionPool[Conexion] = AsyncConnectionPool(
        settings.database_url,
        min_size=2,
        max_size=settings.db_pool_max,
        timeout=settings.db_pool_wait_seconds,
        max_idle=120,
        kwargs={"row_factory": dict_row, "connect_timeout": 5},
        # Si PostgreSQL se reinicia, la conexión muerta se descarta en vez de fallarle al cliente.
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    await pool.open()
    _pool = pool


async def cerrar_pool() -> None:
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        await pool.close()


@asynccontextmanager
async def get_db_connection(
    settings: Settings | None = None,
    *,
    register_pgvector: bool = True,
) -> AsyncIterator[psycopg.AsyncConnection[dict[str, object]]]:
    """Abre una conexión asíncrona a PostgreSQL con soporte pgvector."""
    cfg = settings or get_settings()
    if _pool is not None and _pool.conninfo == cfg.database_url:
        conn = await _pool.getconn()
        try:
            if register_pgvector:
                await register_vector_async(conn)
            yield conn
        finally:
            # Igual que al cerrar una conexión propia: lo que no se confirmó, se deshace.
            await _pool_devolver(conn)
        return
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


async def _pool_devolver(conn: Conexion) -> None:
    if _pool is not None:
        if not conn.closed:
            try:
                await conn.rollback()
            except psycopg.Error:
                await conn.close()
        await _pool.putconn(conn)
    else:
        await conn.close()


async def check_pgvector(settings: Settings | None = None) -> str:
    """Ejecuta SELECT '[1,2,3]'::vector para verificar la extensión pgvector."""
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("SELECT '[1,2,3]'::vector::text AS vec")
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError("No se obtuvo resultado al verificar pgvector")
        return str(row["vec"])
