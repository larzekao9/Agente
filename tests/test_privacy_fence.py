"""Privacy fencing races against isolated PostgreSQL with independent connections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from nova.config import Settings, get_settings
from nova.context.vectors import (
    index_conversation_detached,
    search_conversation_detached,
    to_vector,
)
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.memory.long_term import forget_customer
from nova.memory.privacy import (
    acquire_customer_privacy_fence,
    customer_privacy_version,
)
from nova.orchestration.turn_lock import acquire_conversation_turn_lock

pytestmark = [pytest.mark.integration, pytest.mark.chaos]


@dataclass(frozen=True)
class PrivacyCustomer:
    tenant_id: str
    customer_id: int
    conversation_ids: list[int]
    inbox_ids: list[int]


class BarrierGateway:
    def __init__(self) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.release = asyncio.Event()

    async def embed(self, text: str) -> list[float]:
        await self.started.put(text)
        await self.release.wait()
        return [1.0, *([0.0] * 1023)]

    async def chat(self, _messages: list[ChatMessage], **_: Any) -> ChatResponse:
        return ChatResponse(content="", model_used="test")

    async def health(self) -> bool:
        return True


class ImmediateGateway:
    async def embed(self, _text: str) -> list[float]:
        return [1.0, *([0.0] * 1023)]

    async def chat(self, _messages: list[ChatMessage], **_: Any) -> ChatResponse:
        return ChatResponse(content="", model_used="test")

    async def health(self) -> bool:
        return True


@asynccontextmanager
async def privacy_customer(
    settings: Settings, *, conversation_count: int = 1
) -> AsyncGenerator[PrivacyCustomer, None]:
    database = urlsplit(settings.database_url).path.lstrip("/")
    if database != "nova_ci" and not (
        database.startswith("nova_eval_agent_") and len(database) == len("nova_eval_agent_") + 12
    ):
        pytest.skip("Privacy integration requires a disposable PostgreSQL database")

    tenant = f"privacy-{uuid4().hex}"
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant))
        await cur.execute(
            "INSERT INTO customers (tenant_id, business_scoped_user_id) "
            "VALUES (%s, %s) RETURNING id",
            (tenant, tenant),
        )
        customer_id = int((await cur.fetchone())["id"])
        conversations: list[int] = []
        inbox_ids: list[int] = []
        for i in range(conversation_count):
            await cur.execute(
                "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                "VALUES (%s, %s, %s) RETURNING id",
                (tenant, customer_id, f"chat-{i}-{tenant}"),
            )
            conversation_id = int((await cur.fetchone())["id"])
            conversations.append(conversation_id)
            await cur.execute(
                """
                INSERT INTO inbox_messages
                    (tenant_id, customer_id, conversation_id, external_message_id,
                     idempotency_key, message_type, text_body, raw_payload, received_at)
                VALUES (%s, %s, %s, %s, %s, 'text', %s, '{}', now())
                RETURNING id
                """,
                (
                    tenant,
                    customer_id,
                    conversation_id,
                    f"message-{i}-{tenant}",
                    f"key-{i}-{tenant}",
                    f"Customer preference remembered from conversation {i}",
                ),
            )
            inbox_ids.append(int((await cur.fetchone())["id"]))
        await conn.commit()

    fixture = PrivacyCustomer(tenant, customer_id, conversations, inbox_ids)
    try:
        yield fixture
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT thread_id FROM turn_checkpoint_stages WHERE tenant_id = %s",
                (tenant,),
            )
            stage_threads = [str(row["thread_id"]) for row in await cur.fetchall()]
            await cur.execute("DELETE FROM turn_checkpoint_stages WHERE tenant_id = %s", (tenant,))
            thread_ids = stage_threads + [
                f"{tenant}:{conversation_id}" for conversation_id in conversations
            ]
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                await cur.execute(
                    f"DELETE FROM {table} WHERE thread_id = ANY(%s)",
                    (thread_ids,),
                )
            for table in (
                "conversation_vectors",
                "conversation_summaries",
                "conversation_events",
                "pending_questions",
                "topic_decisions",
                "conversation_topics",
                "customer_memories",
                "customer_profiles",
                "turn_traces",
                "outbox_messages",
                "inbox_messages",
                "audit_logs",
                "conversations",
                "customers",
                "tenants",
            ):
                await cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant,))
            await conn.commit()


async def _wait_for_advisory_wait(settings: Settings) -> None:
    deadline = asyncio.get_running_loop().time() + 10
    while asyncio.get_running_loop().time() < deadline:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid()
                      AND state = 'active'
                      AND wait_event_type = 'Lock'
                      AND query LIKE '%pg_advisory_xact_lock%'
                ) AS waiting
                """
            )
            if (await cur.fetchone())["waiting"]:
                return
        await asyncio.sleep(0.01)
    raise AssertionError("Expected transaction to wait on the customer privacy fence")


async def _insert_vector(
    conn: Any,
    customer: PrivacyCustomer,
    *,
    conversation_id: int,
    source_id: int,
    content: str,
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO conversation_vectors
                (tenant_id, customer_id, conversation_id, source, source_id,
                 chunk_index, role, content, embedding, said_at)
            VALUES (%s, %s, %s, 'inbox', %s, 0, 'user', %s, %s::vector, now())
            """,
            (
                customer.tenant_id,
                customer.customer_id,
                conversation_id,
                source_id,
                content,
                to_vector([1.0, *([0.0] * 1023)]),
            ),
        )


async def test_old_index_and_search_are_rejected_after_forget_during_embedding() -> None:
    settings = get_settings()
    async with privacy_customer(settings, conversation_count=2) as customer:
        gateway = BarrierGateway()
        indexing = [
            asyncio.create_task(
                index_conversation_detached(
                    settings,
                    gateway,
                    tenant_id=customer.tenant_id,
                    conversation_db_id=conversation_id,
                    customer_id=customer.customer_id,
                    exclude_inbox_ids=[],
                )
            )
            for conversation_id in customer.conversation_ids
        ]
        await asyncio.wait_for(gateway.started.get(), timeout=10)
        await asyncio.wait_for(gateway.started.get(), timeout=10)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await forget_customer(
                conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
            )
            await conn.commit()
        gateway.release.set()
        assert await asyncio.gather(*indexing) == [0, 0]

        async with get_db_connection(settings, register_pgvector=False) as conn:
            await _insert_vector(
                conn,
                customer,
                conversation_id=customer.conversation_ids[0],
                source_id=customer.inbox_ids[0],
                content="forgotten preference",
            )
            await conn.commit()
        search_gateway = BarrierGateway()
        searching = asyncio.create_task(
            search_conversation_detached(
                settings,
                search_gateway,
                tenant_id=customer.tenant_id,
                customer_id=customer.customer_id,
                query="remembered customer preference",
                recent=[],
            )
        )
        await asyncio.wait_for(search_gateway.started.get(), timeout=10)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await forget_customer(
                conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
            )
            await conn.commit()
        search_gateway.release.set()
        assert await asyncio.wait_for(searching, timeout=10) == []


async def test_forget_serializes_with_vector_insertion() -> None:
    settings = get_settings()
    async with privacy_customer(settings) as customer:
        writer_ready = asyncio.Event()
        allow_insert = asyncio.Event()
        forget_started = asyncio.Event()

        async def write_vector() -> None:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                version = await acquire_customer_privacy_fence(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                assert version == 0
                writer_ready.set()
                await allow_insert.wait()
                await _insert_vector(
                    conn,
                    customer,
                    conversation_id=customer.conversation_ids[0],
                    source_id=customer.inbox_ids[0],
                    content="stale vector",
                )
                await conn.commit()

        async def forget() -> None:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                forget_started.set()
                await forget_customer(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                await conn.commit()

        writer = asyncio.create_task(write_vector())
        await asyncio.wait_for(writer_ready.wait(), timeout=10)
        eraser = asyncio.create_task(forget())
        await asyncio.wait_for(forget_started.wait(), timeout=10)
        await _wait_for_advisory_wait(settings)
        allow_insert.set()
        await asyncio.wait_for(asyncio.gather(writer, eraser), timeout=15)
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT count(*)::int AS n FROM conversation_vectors WHERE tenant_id = %s",
                (customer.tenant_id,),
            )
            assert int((await cur.fetchone())["n"]) == 0
            assert (
                await customer_privacy_version(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                == 1
            )


async def test_simultaneous_forgets_use_privacy_then_sorted_conversation_locks() -> None:
    settings = get_settings()
    async with privacy_customer(settings, conversation_count=2) as customer:
        first_locked = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()

        async def erase_first() -> None:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await acquire_customer_privacy_fence(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                await acquire_conversation_turn_lock(
                    conn,
                    tenant_id=customer.tenant_id,
                    conversation_id=customer.conversation_ids[0],
                )
                await forget_customer(
                    conn,
                    tenant_id=customer.tenant_id,
                    customer_id=customer.customer_id,
                    locked_conversation_id=customer.conversation_ids[0],
                )
                first_locked.set()
                await release_first.wait()
                await conn.commit()

        async def erase_second() -> None:
            async with get_db_connection(settings, register_pgvector=False) as conn:
                second_started.set()
                await acquire_customer_privacy_fence(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                await acquire_conversation_turn_lock(
                    conn,
                    tenant_id=customer.tenant_id,
                    conversation_id=customer.conversation_ids[1],
                )
                await forget_customer(
                    conn,
                    tenant_id=customer.tenant_id,
                    customer_id=customer.customer_id,
                    locked_conversation_id=customer.conversation_ids[1],
                )
                await conn.commit()

        first = asyncio.create_task(erase_first())
        await asyncio.wait_for(first_locked.wait(), timeout=10)
        second = asyncio.create_task(erase_second())
        await asyncio.wait_for(second_started.wait(), timeout=10)
        await _wait_for_advisory_wait(settings)
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=15)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert (
                await customer_privacy_version(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                == 2
            )


async def test_rollback_tenant_isolation_and_legitimate_post_forget_writes() -> None:
    settings = get_settings()
    async with (
        privacy_customer(settings) as customer,
        privacy_customer(settings) as other_customer,
    ):
        from nova.context.memory import LongTermMemoryService

        memory = LongTermMemoryService()
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await memory.save_memory(
                conn,
                tenant_id=customer.tenant_id,
                customer_id=customer.customer_id,
                memory_key="favorite_color",
                memory_value="blue",
                category="preference",
                provenance="customer_stated",
            )
            await memory.save_memory(
                conn,
                tenant_id=other_customer.tenant_id,
                customer_id=other_customer.customer_id,
                memory_key="favorite_color",
                memory_value="green",
                category="preference",
                provenance="customer_stated",
            )
            await conn.commit()

        async with get_db_connection(settings, register_pgvector=False) as conn:
            await forget_customer(
                conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
            )
            await conn.rollback()
        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert (
                await customer_privacy_version(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                == 0
            )
            assert await memory.get_active_memories(
                conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
            )

        async with get_db_connection(settings, register_pgvector=False) as conn:
            await forget_customer(
                conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
            )
            await conn.commit()
        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert (
                await memory.get_active_memories(
                    conn, tenant_id=customer.tenant_id, customer_id=customer.customer_id
                )
                == []
            )
            assert (
                len(
                    await memory.get_active_memories(
                        conn,
                        tenant_id=other_customer.tenant_id,
                        customer_id=other_customer.customer_id,
                    )
                )
                == 1
            )

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                """
                INSERT INTO inbox_messages
                    (tenant_id, customer_id, conversation_id, external_message_id,
                     idempotency_key, message_type, text_body, raw_payload, received_at)
                VALUES (%s, %s, %s, %s, %s, 'text',
                        'New preference supplied after erasure', '{}', now())
                """,
                (
                    customer.tenant_id,
                    customer.customer_id,
                    customer.conversation_ids[0],
                    f"after-{uuid4().hex}",
                    f"after-{uuid4().hex}",
                ),
            )
            await conn.commit()
        assert (
            await index_conversation_detached(
                settings,
                ImmediateGateway(),
                tenant_id=customer.tenant_id,
                conversation_db_id=customer.conversation_ids[0],
                customer_id=customer.customer_id,
                exclude_inbox_ids=[],
            )
            == 1
        )
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT content FROM conversation_vectors WHERE tenant_id = %s",
                (customer.tenant_id,),
            )
            assert [row["content"] for row in await cur.fetchall()] == [
                "New preference supplied after erasure"
            ]
