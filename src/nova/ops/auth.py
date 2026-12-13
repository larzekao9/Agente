"""Autenticación de operadores para endpoints internos de ops y handoff (sin panel de pagos)."""

import hashlib
from typing import Any

import psycopg
from fastapi import Header, HTTPException, status
from pydantic import BaseModel

from nova.config import get_settings
from nova.infra.db import get_db_connection

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
APPROVAL_ALLOWED_ROLES: frozenset[str] = frozenset({"admin", "owner", "supervisor"})


class PanelAuthorizationError(PermissionError):
    """El rol del operador no está autorizado para ejecutar la acción."""


class PanelActor(BaseModel):
    """Operador autenticado mediante X-Panel-Token."""

    tenant_id: str
    username: str
    role: str


def hash_panel_token(token: str) -> str:
    """Genera hash SHA-256 hex de un token de operador."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def require_panel_actor(
    x_panel_token: str | None = Header(default=None, alias="X-Panel-Token"),
) -> PanelActor:
    """Autentica al operador mediante X-Panel-Token (SHA-256 en panel_users)."""
    if not x_panel_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Panel-Token header",
        )

    token_hash = hash_panel_token(x_panel_token)
    settings = get_settings()
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT tenant_id, username, role
            FROM panel_users
            WHERE api_token_sha256 = %s AND active = TRUE
            LIMIT 1
            """,
            (token_hash,),
        )
        row = await cur.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive panel token",
        )

    return PanelActor(
        tenant_id=str(row["tenant_id"]),
        username=str(row["username"]),
        role=str(row["role"]),
    )


async def create_panel_user(
    conn: AsyncConn,
    *,
    tenant_id: str,
    username: str,
    role: str,
    raw_token: str,
) -> int:
    """Registra o actualiza un operador interno en `panel_users` (para /ops/* y handoff)."""
    token_hash = hash_panel_token(raw_token)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO panel_users (tenant_id, username, role, api_token_sha256, active)
            VALUES (%s, %s, %s, %s, TRUE)
            ON CONFLICT (tenant_id, username) DO UPDATE
                SET role = EXCLUDED.role,
                    api_token_sha256 = EXCLUDED.api_token_sha256,
                    active = TRUE
            RETURNING id
            """,
            (tenant_id, username, role, token_hash),
        )
        row = await cur.fetchone()
    assert row is not None
    return int(row["id"])
