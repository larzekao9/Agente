"""Ordinary PostgreSQL tests; synthetic rolled-back records on the CI database."""

from dataclasses import replace
from urllib.parse import urlsplit

import pytest

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.operations.authorization import ActionSource, authorize_persisted, grant_confirmed_action
from nova.operations.repository import OperationConflict


async def test_grant_is_bound_to_persisted_inbox_customer_and_exact_request() -> None:
    db = urlsplit(get_settings().database_url).path.lstrip("/")
    if db != "nova_ci" and not db.startswith("nova_eval_agent_"):
        pytest.skip("Requires disposable PostgreSQL")
    from uuid import uuid4

    marker = uuid4().hex
    async with get_db_connection(register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO customers (tenant_id, business_scoped_user_id) "
            "VALUES ('default', %s) RETURNING id",
            (marker,),
        )
        customer = await cur.fetchone()
        assert customer is not None
        customer_id = int(str(customer["id"]))
        await cur.execute(
            "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
            "VALUES ('default', %s, %s) RETURNING id",
            (customer_id, marker),
        )
        conversation = await cur.fetchone()
        assert conversation is not None
        conversation_id = int(str(conversation["id"]))
        await cur.execute(
            """
            INSERT INTO inbox_messages
                (tenant_id, customer_id, conversation_id, external_message_id, idempotency_key,
                message_type, text_body, raw_payload, received_at, status, lease_expires_at)
            VALUES ('default', %s, %s, %s, %s, 'text', 'confirmo', '{}', now(),
                    'processing', now() + interval '1 minute') RETURNING id
            """,
            (customer_id, conversation_id, marker, marker),
        )
        row = await cur.fetchone()
        assert row is not None
        source = ActionSource("default", customer_id, conversation_id, int(str(row["id"])), marker)
        params = {
            "integration_id": "booking",
            "operation_type": "reserve",
            "step": "confirm",
            "external_key": marker,
            "payload": b'{"room":1}',
        }
        with pytest.raises(OperationConflict):
            await grant_confirmed_action(conn, replace(source, customer_id=0), **params)
        identity = await grant_confirmed_action(conn, source, **params)
        assert await authorize_persisted(conn, source, identity, params["payload"], marker)
        assert not await authorize_persisted(conn, source, identity, b"changed", marker)
        assert not await authorize_persisted(conn, source, identity, params["payload"], "other")
        assert not await authorize_persisted(
            conn, replace(source, customer_id=0), identity, params["payload"], marker
        )
        assert not await authorize_persisted(
            conn, replace(source, tenant_id="other"), identity, params["payload"], marker
        )
        with pytest.raises(OperationConflict):
            await grant_confirmed_action(conn, source, **(params | {"payload": b"changed"}))
        await conn.rollback()
