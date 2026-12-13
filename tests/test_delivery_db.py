"""Reintentos, avisos de estado y cola contra la base real (se deshace al final)."""

import uuid
from typing import Any

from nova.channel import repository
from nova.channel.delivery import apply_status, delivery_metrics
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.models import ChannelSendError, CustomerIdentity
from nova.channel.splitting import MAX_TEXT
from nova.config import get_settings
from nova.infra.db import get_db_connection


class FlakyAdapter:
    def __init__(self) -> None:
        self.down = True
        self.sent: list[str] = []

    async def send_text(self, recipient: str, text: str) -> str:
        if self.down:
            raise ChannelSendError("caído", status_code=503)
        self.sent.append(text)
        return f"wamid.{uuid.uuid4().hex}"


async def _row(conn: Any, outbox_id: int) -> dict[str, Any]:
    async with conn.cursor() as cur:
        await cur.execute("SELECT * FROM outbox_messages WHERE id = %s", (outbox_id,))
        return dict(await cur.fetchone())


async def test_retry_keeps_order_and_tracks_delivery() -> None:
    settings = get_settings()
    tenant = settings.nova_default_tenant_id
    async with get_db_connection(settings, register_pgvector=False) as conn:
        identity = CustomerIdentity(phone_number="59170009999", business_scoped_user_id=None)
        customer = await repository.upsert_customer(conn, tenant_id=tenant, identity=identity)
        conversation = await repository.upsert_conversation(
            conn,
            tenant_id=tenant,
            customer_id=customer,
            channel="whatsapp",
            external_conversation_id=f"test-{uuid.uuid4().hex}",
            last_inbound_at=None,
        )
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE conversations SET last_inbound_at = now() WHERE id = %s", (conversation,)
            )

        async def queue(text: str) -> int:
            outbox_id = await repository.enqueue_outbox_message(
                conn,
                tenant_id=tenant,
                conversation_db_id=conversation,
                idempotency_key=uuid.uuid4().hex,
                delivery_mode="text",
                payload={"text": text},
            )
            assert outbox_id is not None
            return outbox_id

        first = await queue("uno " * MAX_TEXT)  # sale en varias partes
        last = await queue("dos")
        adapter = FlakyAdapter()
        await dispatch_outbox_batch(conn, tenant_id=tenant, adapter=adapter, limit=1000)
        assert (await _row(conn, first))["status"] == "pending"
        assert (await _row(conn, last))["attempts"] == 0  # no se adelanta

        adapter.down = False
        await dispatch_outbox_batch(conn, tenant_id=tenant, adapter=adapter, limit=1000)
        assert adapter.sent == []  # todavía no toca reintentar
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE outbox_messages SET next_attempt_at = now() WHERE conversation_id = %s",
                (conversation,),
            )
        await dispatch_outbox_batch(conn, tenant_id=tenant, adapter=adapter, limit=1000)
        assert adapter.sent[-1] == "dos" and len(adapter.sent) > 2

        external = (await _row(conn, last))["external_message_id"]
        for status in ("read", "delivered", "failed"):  # desordenados
            await apply_status(conn, tenant_id=tenant, external_id=external, status=status)
        row = await _row(conn, last)
        assert row["status"] == "sent" and row["delivered_at"] and row["read_at"]
        assert (await delivery_metrics(conn, tenant_id=tenant))["leidos"] >= 1
        await conn.rollback()
