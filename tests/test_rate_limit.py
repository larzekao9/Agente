"""Freno por cliente: se avisa una vez y después no se responde hasta que baje el ritmo."""

from __future__ import annotations

import uuid

from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.security.rate_limit import LIMIT_REPLY, check_message_limit


async def test_a_flooding_customer_is_warned_once_and_then_ignored() -> None:
    tenant = f"rl-{uuid.uuid4().hex[:8]}"
    settings = Settings(customer_messages_per_minute=3, customer_messages_per_hour=0)
    async with get_db_connection(register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant)
                )
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, "+59170000004"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                await cur.execute(
                    "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                    "VALUES (%s, %s, 'r') RETURNING id",
                    (tenant, customer),
                )
                conversation = int(str((await cur.fetchone() or {})["id"]))

            async def receive(n: int) -> None:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO inbox_messages (tenant_id, conversation_id, customer_id, "
                        "message_type, text_body, idempotency_key, external_message_id, "
                        "raw_payload, received_at) "
                        "VALUES (%s, %s, %s, 'text', 'hola', %s, %s, '{}', now())",
                        (tenant, conversation, customer, f"{tenant}-{n}", f"{tenant}-{n}"),
                    )

            async def verdict() -> str | None:
                return await check_message_limit(
                    conn, settings, tenant_id=tenant, conversation_id=conversation
                )

            for n in range(3):
                await receive(n)
            assert await verdict() is None
            await receive(3)
            assert await verdict() == LIMIT_REPLY
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO outbox_messages (tenant_id, conversation_id, "
                    "delivery_mode, payload_json, idempotency_key) "
                    "VALUES (%s, %s, 'text', jsonb_build_object('text', %s::text), %s)",
                    (tenant, conversation, LIMIT_REPLY, f"{tenant}-out"),
                )
            assert await verdict() == ""
        finally:
            await conn.rollback()
