"""Integration tests proving ADR-004 staged runtime guarantees on disposable PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from nova.channel import repository
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.memory.long_term import forget_customer
from nova.orchestration import turn_service
from nova.orchestration.graph import ensure_checkpoint_schema, make_thread_id
from nova.security.handoff import take_handoff

pytestmark = pytest.mark.integration


class StubGateway:
    async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResponse:
        return ChatResponse(content="ok", model_used="stub", prompt_tokens=1, completion_tokens=1)

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class FakeChannelAdapter:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, recipient: str, text: str) -> str:
        self.sent.append(text)
        return f"ext-{uuid4().hex[:8]}"

    async def send_buttons(self, recipient: str, body_text: str, buttons: Any) -> str:
        return await self.send_text(recipient, body_text)

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "es",
        body_params: list[str] | None = None,
    ) -> str:
        return await self.send_text(recipient, template_name)


@asynccontextmanager
async def staged_conversation(
    settings: Settings,
) -> AsyncIterator[tuple[str, int, int, int]]:
    """Create an isolated synthetic tenant with one pending inbox message."""
    db = urlsplit(settings.database_url).path.lstrip("/")
    if db != "nova_ci" and not db.startswith("nova_eval_agent_"):
        pytest.skip("Staged runtime integration requires disposable PostgreSQL")
    tenant = "staged-" + uuid4().hex
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant))
        await cur.execute(
            "INSERT INTO customers (tenant_id, business_scoped_user_id) "
            "VALUES (%s, %s) RETURNING id",
            (tenant, f"bsuid-{tenant}"),
        )
        cust_id = int(str((await cur.fetchone())["id"]))
        await cur.execute(
            "INSERT INTO conversations "
            "(tenant_id, customer_id, external_conversation_id, last_inbound_at) "
            "VALUES (%s, %s, %s, now()) RETURNING id",
            (tenant, cust_id, f"chat-{tenant}"),
        )
        conv_id = int(str((await cur.fetchone())["id"]))
        await cur.execute(
            """
            INSERT INTO inbox_messages
                (tenant_id, customer_id, conversation_id, external_message_id, idempotency_key,
                 message_type, text_body, raw_payload, received_at, status)
            VALUES (%s, %s, %s, %s, %s, 'text', 'hola', '{}', now(), 'pending')
            RETURNING id
            """,
            (tenant, cust_id, conv_id, f"wamid-{uuid4().hex[:8]}", f"idem-{uuid4().hex[:8]}"),
        )
        inbox_id = int(str((await cur.fetchone())["id"]))
        await conn.commit()
    try:
        yield tenant, cust_id, conv_id, inbox_id
    finally:
        thread = make_thread_id(tenant, conv_id)
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT thread_id FROM turn_checkpoint_stages WHERE tenant_id = %s", (tenant,)
            )
            stage_ids = [str(r["thread_id"]) for r in await cur.fetchall()]
            for tid in (thread, *stage_ids):
                for cp_tbl in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                    await cur.execute(f"DELETE FROM {cp_tbl} WHERE thread_id = %s", (tid,))
            for tbl in (
                "turn_checkpoint_stages",
                "turn_traces",
                "outbox_messages",
                "audit_logs",
                "conversation_summaries",
                "conversation_events",
                "topic_decisions",
                "pending_questions",
                "conversation_topics",
                "customer_memories",
                "media_files",
                "inbox_messages",
                "conversations",
                "customers",
                "tenants",
            ):
                await cur.execute(f"DELETE FROM {tbl} WHERE tenant_id = %s", (tenant,))
            await conn.commit()


async def test_no_open_transaction_during_external_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={
            "message_wait_seconds": 0,
            "staged_turn_runtime": True,
            "arm_enabled": False,
        }
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, _cust, conv_id, _inbox):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_agent(graph: Any, **kwargs: Any) -> dict[str, Any]:
            assert str(kwargs["thread_id"]).startswith("nova-stage-")
            # Write a checkpoint to the staged thread while outside any turn DB tx.
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "staged_test"},
                {},
            )
            entered.set()
            await release.wait()
            return {"reply_text": "respuesta segura", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", slow_agent)
        adapter = FakeChannelAdapter()
        task = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=tenant,
                conversation_db_id=conv_id,
                gateway=StubGateway(),
                adapter=adapter,
                use_default_arm=False,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=15)
            # Inspect pg_stat_activity from an independent connection during external wait.
            async with (
                get_db_connection(cfg, register_pgvector=False) as probe,
                probe.cursor() as cur,
            ):
                await cur.execute(
                    """
                    SELECT count(*)::int AS n FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid()
                      AND state = 'idle in transaction'
                    """
                )
                row = await cur.fetchone()
                assert row is not None and int(str(row["n"])) == 0
        finally:
            release.set()
        res = await asyncio.wait_for(task, timeout=15)
        assert res["status"] == "processed"
        assert adapter.sent == ["respuesta segura"]
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s",
                (make_thread_id(tenant, conv_id),),
            )
            assert int(str((await cur.fetchone())["n"])) == 1
            await cur.execute(
                "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0


async def test_new_message_during_turn_stays_pending_for_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, cust_id, conv_id, first_inbox_id):
        second_id: int | None = None

        async def agent_with_concurrent_message(graph: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal second_id
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "batch_test"},
                {},
            )
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    """
                    INSERT INTO inbox_messages
                        (tenant_id, customer_id, conversation_id, external_message_id,
                         idempotency_key, message_type, text_body, raw_payload, received_at,
                         status)
                    VALUES (%s, %s, %s, %s, %s, 'text', 'segundo', '{}', now(), 'pending')
                    RETURNING id
                    """,
                    (
                        tenant,
                        cust_id,
                        conv_id,
                        f"wamid-{uuid4().hex[:8]}",
                        f"idem-{uuid4().hex[:8]}",
                    ),
                )
                second_id = int(str((await cur.fetchone())["id"]))
                await conn.commit()
            return {"reply_text": "turno 1", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", agent_with_concurrent_message)
        res = await turn_service.process_conversation_turn(
            settings=cfg,
            tenant_id=tenant,
            conversation_db_id=conv_id,
            gateway=StubGateway(),
            adapter=FakeChannelAdapter(),
            use_default_arm=False,
        )
        assert res["status"] == "processed"
        assert second_id is not None
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id, status FROM inbox_messages WHERE tenant_id = %s ORDER BY id",
                (tenant,),
            )
            rows = list(await cur.fetchall())
        assert rows == [
            {"id": first_inbox_id, "status": "processed"},
            {"id": second_id, "status": "pending"},
        ]


async def test_publish_failure_rolls_back_atomically_and_discards_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={
            "message_wait_seconds": 0,
            "staged_turn_runtime": True,
            "arm_enabled": False,
            "inbox_max_attempts": 3,
        }
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, _cust, conv_id, inbox_id):

        async def write_stage_ok(graph: Any, **kwargs: Any) -> dict[str, Any]:
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "rollback_test"},
                {},
            )
            return {"reply_text": "no publicar", "route": "atencion"}

        async def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("injected publish failure")

        monkeypatch.setattr(turn_service, "run_agent_turn", write_stage_ok)
        monkeypatch.setattr(repository, "mark_inbox_processed", boom)
        adapter = FakeChannelAdapter()
        with pytest.raises(RuntimeError, match="injected publish failure"):
            await turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=tenant,
                conversation_db_id=conv_id,
                gateway=StubGateway(),
                adapter=adapter,
                use_default_arm=False,
            )
        assert adapter.sent == []
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s",
                (make_thread_id(tenant, conv_id),),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute(
                "SELECT count(*)::int AS n FROM outbox_messages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute(
                "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute(
                "SELECT status, attempts FROM inbox_messages WHERE id = %s", (inbox_id,)
            )
            assert await cur.fetchone() == {"status": "pending", "attempts": 1}


async def test_concurrent_handoff_silences_stale_reply_and_preserves_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, _cust, conv_id, inbox_id):

        async def agent_during_handoff(graph: Any, **kwargs: Any) -> dict[str, Any]:
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "handoff_race"},
                {},
            )
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE conversations SET status = 'handoff', "
                        "handoff_requested_at = now() WHERE tenant_id = %s AND id = %s",
                        (tenant, conv_id),
                    )
                assert (
                    await take_handoff(
                        conn,
                        tenant_id=tenant,
                        conversation_id=conv_id,
                        actor_username="operador_1",
                    )
                    == "taken"
                )
                await conn.commit()
            return {"reply_text": "respuesta obsoleta", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", agent_during_handoff)
        adapter = FakeChannelAdapter()
        res = await turn_service.process_conversation_turn(
            settings=cfg,
            tenant_id=tenant,
            conversation_db_id=conv_id,
            gateway=StubGateway(),
            adapter=adapter,
            use_default_arm=False,
        )
        assert res["status"] == "handoff_silenced"
        assert adapter.sent == []
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT status, handoff_taken_by FROM conversations WHERE id = %s", (conv_id,)
            )
            assert await cur.fetchone() == {"status": "handoff", "handoff_taken_by": "operador_1"}
            await cur.execute("SELECT batch_id FROM inbox_messages WHERE id = %s", (inbox_id,))
            assert (await cur.fetchone())["batch_id"] == "handoff_silenced"
            await cur.execute(
                "SELECT count(*)::int AS n FROM outbox_messages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute(
                "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s",
                (make_thread_id(tenant, conv_id),),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute(
                "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0


@pytest.mark.parametrize("request_forget", [False, True])
async def test_concurrent_privacy_erase_blocks_stale_publication(
    monkeypatch: pytest.MonkeyPatch,
    request_forget: bool,
) -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, cust_id, conv_id, inbox_id):

        if request_forget:
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "UPDATE inbox_messages SET text_body = %s WHERE id = %s",
                    ("confirmo borrar mis datos", inbox_id),
                )
                await conn.commit()

        async def agent_during_erase(graph: Any, **kwargs: Any) -> dict[str, Any]:
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "erase_race"},
                {},
            )
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                await forget_customer(conn, tenant_id=tenant, customer_id=cust_id)
                await conn.commit()
            return {"reply_text": "no resucitar", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", agent_during_erase)
        adapter = FakeChannelAdapter()
        res = await turn_service.process_conversation_turn(
            settings=cfg,
            tenant_id=tenant,
            conversation_db_id=conv_id,
            gateway=StubGateway(),
            adapter=adapter,
            use_default_arm=False,
        )
        assert res["status"] == "no_pending"
        assert adapter.sent == []
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute("SELECT batch_id FROM inbox_messages WHERE id = %s", (inbox_id,))
            assert (await cur.fetchone())["batch_id"] == "privacy_erased"
            await cur.execute(
                "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s",
                (make_thread_id(tenant, conv_id),),
            )
            assert int(str((await cur.fetchone())["n"])) == 0


async def test_cancellation_discards_stage_without_marking_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    await ensure_checkpoint_schema(cfg)
    async with staged_conversation(cfg) as (tenant, _cust, conv_id, inbox_id):
        entered = asyncio.Event()

        async def hang(graph: Any, **kwargs: Any) -> dict[str, Any]:
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "cancel_test"},
                {},
            )
            entered.set()
            await asyncio.sleep(60)
            return {"reply_text": "never", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", hang)
        task = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=tenant,
                conversation_db_id=conv_id,
                gateway=StubGateway(),
                adapter=FakeChannelAdapter(),
                use_default_arm=False,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Give shielded discard task a brief moment to complete.
        await asyncio.sleep(0.2)
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE tenant_id = %s",
                (tenant,),
            )
            assert int(str((await cur.fetchone())["n"])) == 0
            await cur.execute("SELECT status FROM inbox_messages WHERE id = %s", (inbox_id,))
            assert (await cur.fetchone())["status"] == "processing"


async def test_two_workers_same_conversation_and_cross_tenant_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    await ensure_checkpoint_schema(cfg)
    async with (
        staged_conversation(cfg) as (t1, _c1, conv1, _i1),
        staged_conversation(cfg) as (
            t2,
            _c2,
            conv2,
            _i2,
        ),
    ):
        both_in = {t1: asyncio.Event(), t2: asyncio.Event()}
        release = asyncio.Event()
        calls: list[str] = []

        async def parallel_agent(graph: Any, **kwargs: Any) -> dict[str, Any]:
            tenant = str(kwargs["tenant_id"])
            calls.append(tenant)
            await graph.checkpointer.aput(
                {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
                empty_checkpoint(),
                {"source": "parallel_test"},
                {},
            )
            if tenant in both_in and not both_in[tenant].is_set():
                both_in[tenant].set()
                await asyncio.wait_for(release.wait(), timeout=10)
            return {"reply_text": f"ok:{tenant}", "route": "atencion"}

        monkeypatch.setattr(turn_service, "run_agent_turn", parallel_agent)
        adapter1, adapter2 = FakeChannelAdapter(), FakeChannelAdapter()

        # Two independent tenants MUST make progress simultaneously.
        t1_task = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=t1,
                conversation_db_id=conv1,
                gateway=StubGateway(),
                adapter=adapter1,
                use_default_arm=False,
                wait_for_lock=False,
            )
        )
        # Competing worker on same conversation t1/conv1 MUST NOT duplicate processing.
        t1_dup_task = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=t1,
                conversation_db_id=conv1,
                gateway=StubGateway(),
                adapter=adapter1,
                use_default_arm=False,
                wait_for_lock=False,
            )
        )
        t2_task = asyncio.create_task(
            turn_service.process_conversation_turn(
                settings=cfg,
                tenant_id=t2,
                conversation_db_id=conv2,
                gateway=StubGateway(),
                adapter=adapter2,
                use_default_arm=False,
                wait_for_lock=False,
            )
        )
        await asyncio.wait_for(asyncio.gather(both_in[t1].wait(), both_in[t2].wait()), timeout=10)
        release.set()
        r1, r1_dup, r2 = await asyncio.wait_for(
            asyncio.gather(t1_task, t1_dup_task, t2_task), timeout=15
        )
        assert sorted([r1["status"], r1_dup["status"]]) == ["busy", "processed"]
        assert r2["status"] == "processed"
        assert adapter1.sent == [f"ok:{t1}"]
        assert adapter2.sent == [f"ok:{t2}"]
        assert calls.count(t1) == 1
        assert calls.count(t2) == 1


async def test_ambiguous_commit_recovers_from_durable_evidence() -> None:
    cfg = get_settings().model_copy(
        update={"message_wait_seconds": 0, "staged_turn_runtime": True, "arm_enabled": False}
    )
    async with staged_conversation(cfg) as (tenant, _cust, conv_id, inbox_id):
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            outbox_id = await repository.enqueue_outbox_message(
                conn,
                tenant_id=tenant,
                conversation_db_id=conv_id,
                idempotency_key=f"reply:{conv_id}:{inbox_id}",
                delivery_mode="text",
                payload={"text": "recuperado"},
            )
            await repository.mark_inbox_processed(
                conn, tenant_id=tenant, message_ids=[inbox_id], batch_id="batch_ambig1"
            )
            await conn.commit()
        recovered = await turn_service._batch_already_committed(
            cfg,
            tenant_id=tenant,
            conversation_id=conv_id,
            message_ids=[inbox_id],
            batch_id="batch_ambig1",
        )
        assert recovered == outbox_id
        missing = await turn_service._batch_already_committed(
            cfg,
            tenant_id=tenant,
            conversation_id=conv_id,
            message_ids=[inbox_id],
            batch_id="batch_other",
        )
        assert missing is None
