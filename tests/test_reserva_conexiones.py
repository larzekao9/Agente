"""Pruebas de reserva de conexiones y apagado de Ollama en producción (Punto 4)."""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from nova.agente import turno_con_herramientas
from nova.config import Settings
from nova.infra.db import abrir_pool, cerrar_pool, get_db_connection
from nova.main import create_app
from nova.orchestration import turn_service
from tests.apoyo_fusion import AJUSTES, IA, ArmFisico, Cliente, Kapso
from tests.test_agente_herramientas import herramienta, texto


def _prod_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "nova_env": "production",
        "kapso_api_key": SecretStr("k"),
        "kapso_webhook_secret": SecretStr("s"),
        "arm_api_key": SecretStr("a"),
        "arm_events_secret": SecretStr("e"),
        "anthropic_api_key": SecretStr("c"),
    }
    base.update(overrides)
    return Settings(**base)


def test_1_produccion_con_memoria_vectorial_falla_y_apagada_arranca() -> None:
    cfg_mal = _prod_settings(memoria_vectorial=True)
    with pytest.raises(RuntimeError, match="Ollama|MEMORIA_VECTORIAL"):
        create_app(cfg_mal)

    cfg_bien = _prod_settings(memoria_vectorial=False)
    app = create_app(cfg_bien)
    assert app is not None


def test_2_db_pool_max_menor_que_turnos_mas_4_falla_validacion() -> None:
    with pytest.raises(ValidationError):
        Settings(turnos_a_la_vez=10, db_pool_max=13)

    ok = Settings(turnos_a_la_vez=10, db_pool_max=14)
    assert ok.db_pool_max == 14


@pytest.mark.asyncio
async def test_3_related_past_acota_espera_y_libera_conexion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    estado = {"abierta": False, "cerrada": False}

    class FakeConn:
        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def fake_conn(*_a: Any, **_kw: Any) -> Any:
        estado["abierta"] = True
        try:
            yield FakeConn()
        finally:
            estado["cerrada"] = True

    async def slow_index(*_a: Any, **_kw: Any) -> None:
        await asyncio.sleep(5.0)

    monkeypatch.setattr(turn_service, "get_db_connection", fake_conn)
    monkeypatch.setattr(turn_service, "index_conversation", slow_index)

    cfg = Settings(memoria_vectorial=True, memoria_vectorial_segundos=0.2)
    t0 = time.perf_counter()
    res = await turn_service._related_past(
        cfg,
        IA(),  # type: ignore[arg-type]
        tenant_id="default",
        conversation_db_id=1,
        customer_id=1,
        text="hola",
        transcript=[],
        batch_ids=[],
    )
    elapsed = time.perf_counter() - t0

    assert res == []
    assert elapsed < 1.5
    assert estado["abierta"] is True
    assert estado["cerrada"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_4_diez_turnos_con_embed_lento_no_agotan_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AJUSTES.model_copy(
        update={
            "memoria_vectorial": True,
            "memoria_vectorial_segundos": 0.3,
            "db_pool_max": 14,
            "turnos_a_la_vez": 10,
            "db_pool_wait_seconds": 3.0,
            "message_wait_seconds": 0.0,
        }
    )

    class IALentaEmbed(IA):
        async def embed(self, text: str) -> list[float]:
            await asyncio.sleep(5.0)
            return [0.0] * 1024

    async def slow_index(*_a: Any, **_kw: Any) -> None:
        await asyncio.sleep(5.0)

    monkeypatch.setattr(turn_service, "index_conversation", slow_index)

    tenant = f"t_pool_{uuid.uuid4().hex[:10]}"
    clientes: list[Cliente] = []
    tareas: list[asyncio.Task[Any]] = []
    await cerrar_pool()
    await abrir_pool(cfg)
    try:
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Test Pool')", (tenant,)
                )
            await conn.commit()

        for i in range(10):
            c = Cliente(settings=cfg)
            c.tenant = tenant
            await c.escribe(f"consulta producto {i}")
            clientes.append(c)

        tareas = [
            asyncio.create_task(
                turn_service.process_conversation_turn(
                    settings=cfg,
                    tenant_id=tenant,
                    conversation_db_id=c.conv,
                    gateway=IALentaEmbed(texto("Listo")),  # type: ignore[arg-type]
                    arm=ArmFisico(),  # type: ignore[arg-type]
                    adapter=Kapso(),  # type: ignore[arg-type]
                )
            )
            for c in clientes
        ]

        # Mientras los 10 turnos corren con embed lento, otra petición debe obtener conexión rápido.
        await asyncio.sleep(0.05)
        t0 = time.perf_counter()
        async with (
            get_db_connection(cfg, register_pgvector=False) as extra_conn,
            extra_conn.cursor() as cur,
        ):
            await cur.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
        wait_elapsed = time.perf_counter() - t0

        assert row is not None and row["ok"] == 1
        assert wait_elapsed < cfg.db_pool_wait_seconds

        resultados = await asyncio.gather(*tareas)
        assert all(r["status"] == "processed" for r in resultados)
    finally:
        for t in tareas:
            if not t.done():
                t.cancel()
        if tareas:
            await asyncio.gather(*tareas, return_exceptions=True)
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                for tabla in (
                    "turn_traces",
                    "conversation_events",
                    "conversation_topics",
                    "conversation_vectors",
                    "conversation_summaries",
                    "customer_memories",
                    "customer_profiles",
                    "outbox_messages",
                    "inbox_messages",
                    "conversations",
                    "customers",
                    "tenants",
                ):
                    await cur.execute(f"DELETE FROM {tabla} WHERE tenant_id = %s", (tenant,))
            await conn.commit()
        await cerrar_pool()


@pytest.mark.asyncio
async def test_5_con_memoria_vectorial_apagada_no_llama_embed_en_todo_el_turno() -> None:
    embed_llamado = False

    class IASinEmbed(IA):
        async def embed(self, text: str) -> list[float]:
            nonlocal embed_llamado
            embed_llamado = True
            return [0.0] * 1024

    cfg = Settings(memoria_vectorial=False)
    ia = IASinEmbed(
        herramienta("buscar_productos", consulta="llave"),
        texto("Tenemos llave de paso."),
    )
    past = await turn_service._related_past(
        cfg,
        ia,  # type: ignore[arg-type]
        tenant_id="default",
        conversation_db_id=1,
        customer_id=1,
        text="llave",
        transcript=[],
        batch_ids=[],
    )
    assert past == []

    await turno_con_herramientas(
        settings=cfg,
        gateway=ia,  # type: ignore[arg-type]
        arm=ArmFisico(),  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        message_id="m-no-embed",
        user_input="tienen llaves?",
        transcript=[],
        related_past=past,
        customer_context="",
        topic_state={},
    )
    assert embed_llamado is False
