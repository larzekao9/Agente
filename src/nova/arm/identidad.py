"""Identificador del cliente ante el ARM (estable aunque luego aparezca el teléfono)."""

from __future__ import annotations

import re
from typing import Any

import structlog

from nova.infra.db import tablas_plataforma

logger = structlog.get_logger(__name__)


def build_resource_id(
    *, phone_number: str | None, business_scoped_user_id: str | None = None
) -> str:
    """Identificador del cliente ante el ARM: su teléfono (llave natural entre sistemas, D6)."""
    if phone_number:
        digitos = re.sub(r"\D", "", phone_number)
        if digitos:
            return f"wa:+{digitos}"
    if business_scoped_user_id:
        return f"bsuid:{business_scoped_user_id}"
    raise ValueError("Se necesita teléfono o BSUID para identificar al cliente ante el ARM")


async def resolver_resource_id(
    conn: Any,
    *,
    tenant_id: str,
    customer_id: int,
    phone_number: str | None,
    business_scoped_user_id: str | None = None,
) -> str:
    """Devuelve el `resource_id` persistido en `identidad_arm` o lo registra si no existe."""
    if not await tablas_plataforma(conn):
        return build_resource_id(
            phone_number=phone_number,
            business_scoped_user_id=business_scoped_user_id,
        )
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT resource_id FROM identidad_arm WHERE customer_id = %s",
            (customer_id,),
        )
        row = await cur.fetchone()
        if row and row.get("resource_id"):
            return str(row["resource_id"])

        calculado = build_resource_id(
            phone_number=phone_number,
            business_scoped_user_id=business_scoped_user_id,
        )
        await cur.execute(
            """
            INSERT INTO identidad_arm (customer_id, tenant_id, resource_id)
            VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (customer_id, tenant_id, calculado),
        )
        await cur.execute(
            "SELECT resource_id FROM identidad_arm WHERE customer_id = %s",
            (customer_id,),
        )
        row2 = await cur.fetchone()
        if row2 and row2.get("resource_id"):
            return str(row2["resource_id"])
        logger.warning(
            "identidad_en_conflicto",
            tenant_id=tenant_id,
            customer_id=customer_id,
            resource_id=calculado,
        )
        return calculado
