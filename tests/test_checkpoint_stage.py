"""Verify staging lifecycle, concurrency, write-fence, and privacy on disposable PostgreSQL."""

import asyncio
from typing import Any

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.checkpoint_stage import (
    cleanup_abandoned_stages,
    discard_checkpoint_stage,
    erase_customer_checkpoints,
    install_stage_write_fence,
    prepare_checkpoint_stage,
    publish_checkpoint_stage,
    stage_write_fence_ready,
    staging_thread_id,
)
from nova.orchestration.graph import ensure_checkpoint_schema, make_thread_id
from nova.orchestration.turn_fence import advance_generation
from nova.orchestration.turn_lock import acquire_conversation_turn_lock
from tests.operation_fixture import operation_source

pytestmark = [pytest.mark.integration, pytest.mark.chaos]


class Counter(TypedDict):
    count: int


def increment(state: Counter) -> Counter:
    return {"count": state["count"] + 1}


async def _wait_for_lock_wait(settings: Any, query_fragment: str) -> None:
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
                      AND query LIKE %s
                ) AS waiting
                """,
                (f"%{query_fragment}%",),
            )
            if (await cur.fetchone())["waiting"]:
                return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Expected a database lock wait in {query_fragment!r}")


async def test_checkpoint_stage_isolated_and_rollback() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        canonical = make_thread_id(source.tenant_id, source.conversation_id)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            await conn.commit()
        original = {"configurable": {"thread_id": canonical}}
        builder = StateGraph(Counter)
        builder.add_node("increment", increment)
        builder.add_edge(START, "increment")
        builder.add_edge("increment", END)
        async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as saver:
            graph = builder.compile(checkpointer=saver)
            staged = None
            try:
                assert await graph.ainvoke({"count": 1}, original) == {"count": 2}
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    staged = await prepare_checkpoint_stage(
                        conn, **scope, generation=generation, message_ids=[source.inbox_id]
                    )
                    await conn.commit()
                provisional = {"configurable": {"thread_id": staged}}
                assert (await graph.aget_state(provisional)).values == {"count": 2}
                assert await graph.ainvoke({"count": 2}, provisional) == {"count": 3}
                assert (await graph.aget_state(original)).values == {"count": 2}
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    assert await publish_checkpoint_stage(
                        conn,
                        **scope,
                        generation=generation,
                        message_ids=[source.inbox_id],
                        staged=staged,
                    )
                    await conn.rollback()
                assert (await graph.aget_state(original)).values == {"count": 2}
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    assert await publish_checkpoint_stage(
                        conn,
                        **scope,
                        generation=generation,
                        message_ids=[source.inbox_id],
                        staged=staged,
                    )
                    await conn.commit()
                assert (await graph.aget_state(original)).values == {"count": 3}
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    await advance_generation(conn, **scope)
                    await conn.commit()
                    assert not await publish_checkpoint_stage(
                        conn,
                        **scope,
                        generation=generation,
                        message_ids=[source.inbox_id],
                        staged=staged,
                    )
                    await conn.rollback()
                assert (await graph.aget_state(original)).values == {"count": 3}
            finally:
                if staged is not None:
                    async with get_db_connection(cfg, register_pgvector=False) as conn:
                        assert not await discard_checkpoint_stage(
                            conn, **scope, generation=generation + 1, staged=staged
                        )
                        assert await discard_checkpoint_stage(
                            conn, **scope, generation=generation, staged=staged
                        )
                        await conn.rollback()
                    stage_config = {"configurable": {"thread_id": staged}}
                    assert await saver.aget_tuple(stage_config) is not None
                    async with get_db_connection(cfg, register_pgvector=False) as conn:
                        assert await discard_checkpoint_stage(
                            conn, **scope, generation=generation, staged=staged
                        )
                        await conn.commit()
                    assert await saver.aget_tuple(stage_config) is None
                await saver.adelete_thread(canonical)


async def test_stage_write_guard_rejects_unregistered_thread() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            await install_stage_write_fence(conn)
            generation = await advance_generation(conn, **scope)
            staged = await prepare_checkpoint_stage(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            await conn.commit()
        builder = StateGraph(Counter)
        builder.add_node("increment", increment)
        builder.add_edge(START, "increment")
        builder.add_edge("increment", END)
        async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as saver:
            graph = builder.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": staged}}
            try:
                assert await graph.ainvoke({"count": 1}, config) == {"count": 2}
            finally:
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    await discard_checkpoint_stage(
                        conn, **scope, generation=generation, staged=staged
                    )
                    await conn.commit()
            assert await saver.aget_tuple(config) is None
            for thread_id in (staged, staging_thread_id()):
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    async with conn.cursor() as cur:
                        with pytest.raises(psycopg.errors.ForeignKeyViolation):
                            await cur.execute(
                                """
                                INSERT INTO checkpoint_blobs
                                    (thread_id, checkpoint_ns, channel, version, type, blob)
                                VALUES (%s, '', 'test', '1', 'empty', NULL)
                                """,
                                (thread_id,),
                            )
                    await conn.rollback()
            assert await saver.aget_tuple(config) is None


class SubState(TypedDict):
    count: int
    items: list[str]


def sub_step(state: SubState) -> SubState:
    return {"count": state["count"] + 10, "items": [*state["items"], f"n={state['count']}"]}


def build_subgraph_counter() -> Any:
    sub = StateGraph(SubState)
    sub.add_node("sub_step", sub_step)
    sub.add_edge(START, "sub_step")
    sub.add_edge("sub_step", END)
    compiled_sub = sub.compile(checkpointer=False)

    root = StateGraph(SubState)
    root.add_node("child", compiled_sub)
    root.add_edge(START, "child")
    root.add_edge("child", END)
    return root


async def test_stage_roundtrip_subgraphs_blobs_writes_and_history() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        canonical = make_thread_id(source.tenant_id, source.conversation_id)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            await conn.commit()
        original_cfg = {"configurable": {"thread_id": canonical}}
        builder = build_subgraph_counter()
        async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as saver:
            graph = builder.compile(checkpointer=saver)
            try:
                assert await graph.ainvoke({"count": 1, "items": ["a"]}, original_cfg) == {
                    "count": 11,
                    "items": ["a", "n=1"],
                }
                orig_tuple = await saver.aget_tuple(original_cfg)
                assert orig_tuple is not None
                await saver.aput_writes(
                    orig_tuple.config, [("items", ["pending"])], task_id="task-rt"
                )
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    staged = await prepare_checkpoint_stage(
                        conn, **scope, generation=generation, message_ids=[source.inbox_id]
                    )
                    await conn.commit()
                stage_cfg = {"configurable": {"thread_id": staged}}
                assert await graph.ainvoke({"count": 11, "items": ["a", "n=1"]}, stage_cfg) == {
                    "count": 21,
                    "items": ["a", "n=1", "n=11"],
                }
                assert (await graph.aget_state(original_cfg)).values["count"] == 11
                async with get_db_connection(cfg, register_pgvector=False) as conn:
                    assert await publish_checkpoint_stage(
                        conn,
                        **scope,
                        generation=generation,
                        message_ids=[source.inbox_id],
                        staged=staged,
                        consume=True,
                    )
                    await conn.commit()
                final_state = await graph.aget_state(original_cfg)
                assert final_state.values == {"count": 21, "items": ["a", "n=1", "n=11"]}
                history = [s async for s in graph.aget_state_history(original_cfg)]
                assert len(history) >= 2
                assert await saver.aget_tuple(stage_cfg) is None
                async with (
                    get_db_connection(cfg, register_pgvector=False) as conn,
                    conn.cursor() as cur,
                ):
                    await cur.execute(
                        "SELECT count(*)::int AS n FROM turn_checkpoint_stages "
                        "WHERE tenant_id = %s",
                        (source.tenant_id,),
                    )
                    assert (await cur.fetchone())["n"] == 0
                    await cur.execute(
                        "SELECT count(*)::int AS n FROM checkpoint_writes "
                        "WHERE thread_id = %s AND task_id = 'task-rt'",
                        (canonical,),
                    )
                    assert (await cur.fetchone())["n"] == 1
                    await cur.execute(
                        "SELECT count(*)::int AS n FROM checkpoints "
                        "WHERE thread_id = %s AND metadata::text LIKE '%%nova-stage-%%'",
                        (canonical,),
                    )
                    assert (await cur.fetchone())["n"] == 0
            finally:
                await saver.adelete_thread(canonical)


async def test_discard_and_concurrent_writer_cannot_resurrect_or_deadlock() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        canonical = make_thread_id(source.tenant_id, source.conversation_id)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            staged = await prepare_checkpoint_stage(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            await conn.commit()
        async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as saver:
            try:
                async with (
                    get_db_connection(cfg, register_pgvector=False) as first,
                    get_db_connection(cfg, register_pgvector=False) as second,
                ):
                    assert first.info.backend_pid != second.info.backend_pid
                    async with first.cursor() as cur:
                        await cur.execute(
                            """
                            INSERT INTO checkpoint_blobs
                                (thread_id, checkpoint_ns, channel, version, type, blob)
                            VALUES (%s, '', 'c1', '1', 'empty', NULL)
                            """,
                            (staged,),
                        )
                    discard_task = asyncio.create_task(
                        discard_checkpoint_stage(
                            second, **scope, generation=generation, staged=staged
                        )
                    )
                    await _wait_for_lock_wait(cfg, "DELETE FROM turn_checkpoint_stages")
                    assert not discard_task.done()
                    await first.commit()
                    assert await asyncio.wait_for(discard_task, timeout=10) is True
                    await second.commit()
                async with get_db_connection(cfg, register_pgvector=False) as stale:
                    async with stale.cursor() as cur:
                        with pytest.raises(psycopg.errors.ForeignKeyViolation):
                            await cur.execute(
                                """
                                INSERT INTO checkpoint_blobs
                                    (thread_id, checkpoint_ns, channel, version, type, blob)
                                VALUES (%s, '', 'c2', '1', 'empty', NULL)
                                """,
                                (staged,),
                            )
                    await stale.rollback()
                assert await saver.aget_tuple({"configurable": {"thread_id": staged}}) is None
            finally:
                await saver.adelete_thread(canonical)


async def test_concurrent_cleanup_abandoned_preserves_active_and_isolates_tenant() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as active_src, operation_source(cfg) as stale_src:
        await ensure_checkpoint_schema(cfg)
        active_scope = {
            "tenant_id": active_src.tenant_id,
            "conversation_id": active_src.conversation_id,
        }
        stale_scope = {
            "tenant_id": stale_src.tenant_id,
            "conversation_id": stale_src.conversation_id,
        }
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            active_gen = await advance_generation(conn, **active_scope)
            active_stage = await prepare_checkpoint_stage(
                conn, **active_scope, generation=active_gen, message_ids=[active_src.inbox_id]
            )
            stale_gen = await advance_generation(conn, **stale_scope)
            stale_stage = await prepare_checkpoint_stage(
                conn, **stale_scope, generation=stale_gen, message_ids=[stale_src.inbox_id]
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE turn_checkpoint_stages SET created_at = now() - interval '1 day' "
                    "WHERE tenant_id = %s",
                    (active_src.tenant_id,),
                )
                await cur.execute(
                    "UPDATE inbox_messages "
                    "SET lease_expires_at = clock_timestamp() - interval '1s' "
                    "WHERE tenant_id = %s AND id = %s",
                    (stale_src.tenant_id, stale_src.inbox_id),
                )
            await conn.commit()

        try:
            assert await cleanup_abandoned_stages(cfg, tenant_id=active_src.tenant_id) == 0
            results = await asyncio.gather(
                cleanup_abandoned_stages(cfg, tenant_id=stale_src.tenant_id),
                cleanup_abandoned_stages(cfg, tenant_id=stale_src.tenant_id),
            )
            assert sum(results) == 1
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT thread_id FROM turn_checkpoint_stages WHERE tenant_id = %s",
                    (active_src.tenant_id,),
                )
                assert [r["thread_id"] for r in await cur.fetchall()] == [active_stage]
                await cur.execute(
                    "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE tenant_id = %s",
                    (stale_src.tenant_id,),
                )
                assert (await cur.fetchone())["n"] == 0
        finally:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                await discard_checkpoint_stage(
                    conn, **active_scope, generation=active_gen, staged=active_stage
                )
                await discard_checkpoint_stage(
                    conn, **stale_scope, generation=stale_gen, staged=stale_stage
                )
                await conn.commit()


async def test_write_fence_rejects_non_hex_stage_and_wrong_tenant_discard() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as first_src, operation_source(cfg) as other_src:
        await ensure_checkpoint_schema(cfg)
        scope = {"tenant_id": first_src.tenant_id, "conversation_id": first_src.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            staged = await prepare_checkpoint_stage(
                conn, **scope, generation=generation, message_ids=[first_src.inbox_id]
            )
            await conn.commit()
        try:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                assert not await discard_checkpoint_stage(
                    conn,
                    tenant_id=other_src.tenant_id,
                    conversation_id=first_src.conversation_id,
                    generation=generation,
                    staged=staged,
                )
                await conn.rollback()
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                async with conn.cursor() as cur:
                    with pytest.raises(psycopg.errors.ForeignKeyViolation):
                        await cur.execute(
                            """
                            INSERT INTO checkpoint_blobs
                                (thread_id, checkpoint_ns, channel, version, type, blob)
                            VALUES ('nova-stage-not-hex-suffix', '', 'test', '1', 'empty', NULL)
                            """
                        )
                await conn.rollback()
        finally:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                assert await discard_checkpoint_stage(
                    conn, **scope, generation=generation, staged=staged
                )
                await conn.commit()


async def test_checkpoint_stage_rejects_an_obsolete_privacy_version() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            staged = await prepare_checkpoint_stage(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            await conn.commit()
        try:
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "UPDATE customers SET privacy_version = privacy_version + 1 "
                    "WHERE tenant_id = %s AND id = %s",
                    (source.tenant_id, source.customer_id),
                )
                await conn.commit()
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                assert not await publish_checkpoint_stage(
                    conn,
                    **scope,
                    generation=generation,
                    message_ids=[source.inbox_id],
                    staged=staged,
                )
                await conn.commit()
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                with pytest.raises(psycopg.errors.ForeignKeyViolation):
                    await cur.execute(
                        """
                        INSERT INTO checkpoint_blobs
                            (thread_id, checkpoint_ns, channel, version, type, blob)
                        VALUES (%s, '', 'stale', '1', 'empty', NULL)
                        """,
                        (staged,),
                    )
                await conn.rollback()
        finally:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                await discard_checkpoint_stage(conn, **scope, generation=generation, staged=staged)
                await conn.commit()


async def test_privacy_erase_and_abandoned_cleanup_do_not_deadlock() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        await ensure_checkpoint_schema(cfg)
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            staged = await prepare_checkpoint_stage(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE inbox_messages SET lease_expires_at = "
                    "clock_timestamp() - interval '1 second' WHERE id = %s",
                    (source.inbox_id,),
                )
            await conn.commit()

        async with get_db_connection(cfg, register_pgvector=False) as holder:
            await acquire_conversation_turn_lock(
                holder, tenant_id=source.tenant_id, conversation_id=source.conversation_id
            )
            erasing = asyncio.create_task(
                _forget_for_checkpoint_race(cfg, source.tenant_id, source.customer_id)
            )
            await _wait_for_lock_wait(cfg, "pg_advisory_xact_lock")
            assert await cleanup_abandoned_stages(cfg, tenant_id=source.tenant_id) == 0
            await holder.commit()
            await asyncio.wait_for(erasing, timeout=10)

        async with (
            get_db_connection(cfg, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE thread_id = %s",
                (staged,),
            )
            assert int((await cur.fetchone())["n"]) == 0
            await cur.execute(
                "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s",
                (make_thread_id(source.tenant_id, source.conversation_id),),
            )
            assert int((await cur.fetchone())["n"]) == 0


async def _forget_for_checkpoint_race(settings: Any, tenant_id: str, customer_id: int) -> None:
    from nova.memory.long_term import forget_customer

    async with get_db_connection(settings, register_pgvector=False) as conn:
        await forget_customer(conn, tenant_id=tenant_id, customer_id=customer_id)
        await conn.commit()


async def test_erase_customer_checkpoints_and_concurrent_fence_install() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as first_src, operation_source(cfg) as second_src:
        await ensure_checkpoint_schema(cfg)

        async def install_and_commit(conn: Any) -> None:
            await install_stage_write_fence(conn)
            await conn.commit()

        async with (
            get_db_connection(cfg, register_pgvector=False) as c1,
            get_db_connection(cfg, register_pgvector=False) as c2,
        ):
            await asyncio.wait_for(
                asyncio.gather(install_and_commit(c1), install_and_commit(c2)),
                timeout=10,
            )
            assert await stage_write_fence_ready(c1) is True
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            g1 = await advance_generation(
                conn, tenant_id=first_src.tenant_id, conversation_id=first_src.conversation_id
            )
            s1 = await prepare_checkpoint_stage(
                conn,
                tenant_id=first_src.tenant_id,
                conversation_id=first_src.conversation_id,
                generation=g1,
                message_ids=[first_src.inbox_id],
            )
            g2 = await advance_generation(
                conn, tenant_id=second_src.tenant_id, conversation_id=second_src.conversation_id
            )
            s2 = await prepare_checkpoint_stage(
                conn,
                tenant_id=second_src.tenant_id,
                conversation_id=second_src.conversation_id,
                generation=g2,
                message_ids=[second_src.inbox_id],
            )
            await conn.commit()
        try:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                erased = await erase_customer_checkpoints(
                    conn, tenant_id=first_src.tenant_id, customer_id=first_src.customer_id
                )
                await conn.commit()
            assert erased["canonical_deleted"] == 1
            assert erased["stages_deleted"] == 1
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE thread_id = %s",
                    (s1,),
                )
                assert (await cur.fetchone())["n"] == 0
                await cur.execute(
                    "SELECT count(*)::int AS n FROM turn_checkpoint_stages WHERE thread_id = %s",
                    (s2,),
                )
                assert (await cur.fetchone())["n"] == 1
        finally:
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                await discard_checkpoint_stage(
                    conn,
                    tenant_id=second_src.tenant_id,
                    conversation_id=second_src.conversation_id,
                    generation=g2,
                    staged=s2,
                )
                await conn.commit()
