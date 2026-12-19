"""Synthetic persisted input on explicitly disposable PostgreSQL only."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.operations.authorization import ActionSource


@asynccontextmanager
async def operation_source(
    settings: Settings,
    *,
    tenant: str | None = None,
) -> AsyncIterator[ActionSource]:
    db = urlsplit(settings.database_url).path.lstrip("/")
    if db != "nova_ci" and not db.startswith("nova_eval_agent_"):
        pytest.skip("Protected operation integration requires disposable PostgreSQL")
    marker = "operation-" + uuid4().hex
    if tenant is not None and (tenant != "nova-ci-arm-http" or db != "nova_ci"):
        raise ValueError("Fixed tenant only permitted in real ARM CI")
    tenant = tenant or marker
    # All persisted test rows live in a unique synthetic tenant.
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, marker))
        await cur.execute(
            "INSERT INTO customers (tenant_id, business_scoped_user_id) "
            "VALUES (%s, %s) RETURNING id",
            (tenant, marker),
        )
        row = await cur.fetchone()
        assert row is not None
        customer = int(str(row["id"]))
        await cur.execute(
            "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
            "VALUES (%s, %s, %s) RETURNING id",
            (tenant, customer, marker),
        )
        row = await cur.fetchone()
        assert row is not None
        conversation = int(str(row["id"]))
        await cur.execute(
            """
            INSERT INTO inbox_messages
                (tenant_id, customer_id, conversation_id, external_message_id, idempotency_key,
                 message_type, text_body, raw_payload, received_at, status, lease_expires_at)
            VALUES (%s, %s, %s, %s, %s, 'text', 'sí confirmo', '{}', now(),
                    'processing', now() + interval '5 minutes') RETURNING id
            """,
            (tenant, customer, conversation, marker, marker),
        )
        row = await cur.fetchone()
        assert row is not None
        source = ActionSource(tenant, customer, conversation, int(str(row["id"])), marker)
        await conn.commit()
    try:
        yield source
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            for table in (
                "audit_logs",
                "operational_alerts",
                "external_operation_requests",
                "external_operations",
                "external_operation_authorizations",
                "inbox_messages",
                "conversations",
                "customers",
                "tenants",
            ):
                # Only the fixed table names above and the unique fixture tenant.
                await cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant,))
            await conn.commit()
