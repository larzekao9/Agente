"""Verify staging against the actual pinned PostgreSQL saver schema."""

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.checkpoint_stage import (
    discard_checkpoint_stage,
    install_stage_write_fence,
    prepare_checkpoint_stage,
    publish_checkpoint_stage,
    staging_thread_id,
)
from nova.orchestration.graph import ensure_checkpoint_schema, make_thread_id
from nova.orchestration.turn_fence import advance_generation
from tests.operation_fixture import operation_source

pytestmark = pytest.mark.integration


class Counter(TypedDict):
    count: int


def increment(state: Counter) -> Counter:
    return {"count": state["count"] + 1}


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
