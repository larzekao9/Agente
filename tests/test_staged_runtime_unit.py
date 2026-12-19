"""Unit tests for ADR-004 staged runtime helpers (no PostgreSQL required)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from nova.config import Settings
from nova.context import rag as rag_module
from nova.context import vectors as vectors_module
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.memory import turn as memory_turn_module
from nova.orchestration.checkpoint_stage import is_staging_thread_id, staging_thread_id
from nova.orchestration.graph import make_thread_id


def test_staging_thread_id_is_disjoint_from_canonical() -> None:
    stage = staging_thread_id()
    canonical = make_thread_id("tenant-a", 42)
    assert is_staging_thread_id(stage)
    assert not is_staging_thread_id(canonical)
    assert stage != canonical
    assert stage.startswith("nova-stage-")
    assert len(stage) == len("nova-stage-") + 32


def test_staged_turn_runtime_enabled_by_default() -> None:
    cfg = Settings(nova_env="development")
    assert cfg.staged_turn_runtime is True


async def test_rag_answer_detached_calls_gateway_outside_db_connection(
    monkeypatch: Any,
) -> None:
    open_conns = 0
    seen_during_embed: list[int] = []
    seen_during_chat: list[int] = []

    class FakeCursor:
        async def __aenter__(self) -> FakeCursor:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, *_: Any) -> None:
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

        async def fetchone(self) -> dict[str, Any] | None:
            return None

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def fake_conn(*_: Any, **__: Any) -> Any:
        nonlocal open_conns
        open_conns += 1
        try:
            yield FakeConn()
        finally:
            open_conns -= 1

    class SpyGateway:
        async def embed(self, text: str) -> list[float]:
            seen_during_embed.append(open_conns)
            return [0.1] * 4

        async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResponse:
            seen_during_chat.append(open_conns)
            return ChatResponse(
                content='{"supported": true, "answer": "ok", "reason": "test"}',
                model_used="stub",
            )

        async def health(self) -> bool:
            return True

    import nova.infra.db as db_module

    monkeypatch.setattr(db_module, "get_db_connection", fake_conn)
    monkeypatch.setattr(rag_module, "get_corpus_fingerprint", _return("fp1"))
    monkeypatch.setattr(rag_module, "lookup_non_personal_cache", _return(None))
    chunk = rag_module.RetrievedChunk(
        chunk_id=1,
        doc_key="pol",
        category="politica",
        doc_version=1,
        title="Politica",
        content="Horario de 8 a 18",
        similarity=0.9,
    )
    monkeypatch.setattr(rag_module, "search_knowledge_chunks_by_vector", _return([chunk]))
    monkeypatch.setattr(rag_module, "store_non_personal_cache", _return(None))

    svc = rag_module.SelfCorrectiveRagService(gateway=SpyGateway())
    res = await svc.answer_detached(
        Settings(nova_env="development"), tenant_id="t1", query="horario de atencion?"
    )
    assert res.grounded is True
    assert seen_during_embed == [0]
    assert seen_during_chat == [0]
    assert open_conns == 0


async def test_vectors_detached_embed_outside_db_connection(monkeypatch: Any) -> None:
    open_conns = 0
    seen_during_embed: list[int] = []

    class FakeCursor:
        rowcount = 1

        async def __aenter__(self) -> FakeCursor:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, *_: Any) -> None:
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return [
                {
                    "source": "inbox",
                    "source_id": 1,
                    "role": "user",
                    "body": "Quiero comprar martillos grandes",
                    "said_at": 1,
                }
            ]

        async def fetchone(self) -> dict[str, int]:
            return {"privacy_version": 0}

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def fake_conn(*_: Any, **__: Any) -> Any:
        nonlocal open_conns
        open_conns += 1
        try:
            yield FakeConn()
        finally:
            open_conns -= 1

    class SpyGateway:
        async def embed(self, text: str) -> list[float]:
            seen_during_embed.append(open_conns)
            return [0.2] * 4

        async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResponse:
            return ChatResponse(content="", model_used="stub")

        async def health(self) -> bool:
            return True

    import nova.infra.db as db_module

    monkeypatch.setattr(db_module, "get_db_connection", fake_conn)
    saved = await vectors_module.index_conversation_detached(
        Settings(nova_env="development"),
        SpyGateway(),
        tenant_id="t1",
        conversation_db_id=1,
        customer_id=1,
        exclude_inbox_ids=[],
    )
    assert saved == 1
    assert seen_during_embed == [0]
    assert open_conns == 0


async def test_prepare_memory_defers_forget_until_store_memory(monkeypatch: Any) -> None:
    forgotten: list[tuple[str, int]] = []

    async def fake_forget(conn: Any, *, tenant_id: str, customer_id: int, **_: Any) -> None:
        forgotten.append((tenant_id, customer_id))

    monkeypatch.setattr(memory_turn_module, "forget_customer", fake_forget)

    mem = await memory_turn_module.prepare_memory(
        object(),
        tenant_id="t1",
        customer_id=9,
        conversation_id=3,
        text="confirmo borrar mis datos",
    )
    assert mem.forget is True
    assert mem.pending_forget is True
    assert forgotten == []

    reply = await memory_turn_module.store_memory(
        object(), mem, {"reply_text": "Listo"}, source_inbox_id=1
    )
    assert reply == "Listo"
    assert forgotten == [("t1", 9)]


def _return(value: Any) -> Any:
    async def _fn(*_: Any, **__: Any) -> Any:
        return value

    return _fn
