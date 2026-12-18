"""Pruebas de Fase 1 del Simulador de Chat: activación solo en dev, SSE e ida y vuelta completa."""

import asyncio
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.main import create_app
from nova.sim.broker import SseBroker, sim_broker


class SimStubGateway:
    """Gateway rápido para verificar /sim/send -> webhook -> grafo -> /sim/kapso."""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        user_last = next((m.content for m in reversed(messages) if m.role == "user"), "")
        return ChatResponse(
            content=f"¡Hola! Soy Nova, recibí tu mensaje: {user_last}",
            model_used=model or "sim-stub",
        )

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


def test_sim_mounted_only_in_development() -> None:
    """Seguridad (§5, §6): /sim existe en development y devuelve 404 en production/staging."""
    dev_app = create_app(Settings(nova_env="development"))
    dev_client = TestClient(dev_app)
    resp = dev_client.get("/sim")
    assert resp.status_code == 200
    assert "Simulador WhatsApp" in resp.text
    assert "/sim/stream" in resp.text

    # Valores de mentira: fuera de desarrollo la app exige las claves para arrancar.
    prod_app = create_app(
        Settings(
            nova_env="production",
            kapso_api_key="x" * 32,
            kapso_webhook_secret="x" * 32,
            arm_api_key="x" * 32,
            arm_events_secret="x" * 32,
            operation_keys='{"v1":"abababababababababababababababababababababababababababababababab"}',
            operation_active_key="v1",
        )
    )
    prod_client = TestClient(prod_app)
    assert prod_client.get("/sim").status_code == 404
    assert prod_client.post("/sim/send", json={"text": "hola"}).status_code == 404


async def test_sse_broker_publishes_events_in_order() -> None:
    broker = SseBroker()
    gen = broker.subscribe(heartbeat_seconds=1.0)

    ready_frame = await anext(gen)
    assert "event: ready" in ready_frame

    broker.publish("message", {"id": 1, "text_body": "hola"})
    msg_frame = await anext(gen)
    assert "event: message" in msg_frame
    assert '"text_body": "hola"' in msg_frame

    await gen.aclose()


@pytest.mark.integration
async def test_sim_phase1_roundtrip_hola_and_duplicate_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterio Fase 1: escribo 'hola', pasa por webhook real + grafo + Kapso falso + SSE."""
    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", "sim_phase1_test_secret")
    monkeypatch.setenv("KAPSO_API_KEY", "sim_phase1_api_key")
    monkeypatch.setenv("KAPSO_PHONE_NUMBER_ID", "sim_phone_test")
    get_settings.cache_clear()

    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    run_tag = uuid.uuid4().hex[:8]
    chat_id = f"sim_chat_{run_tag}"
    phone = f"+51977{run_tag[:6]}"
    idem_key = f"sim_idem_{run_tag}"

    sim_app = create_app(settings)
    sim_app.state.sim_model_gateway = SimStubGateway()

    sse_gen = sim_broker.subscribe(heartbeat_seconds=2.0)
    _ = await anext(sse_gen)  # consume initial 'ready' frame

    trace_id: str | None = None
    try:
        transport = httpx.ASGITransport(app=sim_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sim.test") as client:
            # 1. Enviar "hola" desde el simulador
            send_resp = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": phone,
                    "display_name": "Tester Sim",
                    "text": "hola",
                    "idempotency_key": idem_key,
                },
            )
            assert send_resp.status_code == 200
            body = send_resp.json()
            assert body["status"] == "processed"
            assert body["webhook"]["status"] == "accepted"
            trace_id = body["trace_id"]
            assert trace_id is not None

            # 2. Verificar historial en GET /sim/messages: entrante ("hola") y respuesta de Nova
            hist_resp = await client.get("/sim/messages", params={"chat_id": chat_id})
            assert hist_resp.status_code == 200
            messages = hist_resp.json()["messages"]
            assert len(messages) == 2

            inbound, outbound = messages[0], messages[1]
            assert inbound["direction"] == "inbound"
            assert inbound["text_body"] == "hola"
            assert inbound["delivery_status"] == "read"
            assert inbound["trace_id"] == trace_id

            assert outbound["direction"] == "outbound"
            assert outbound["sender_role"] == "nova"
            assert "¡Hola!" in outbound["text_body"]

            # 3. Verificar que SSE recibió los eventos en tiempo real (inbound, typing, outbound...)
            collected_frames: list[str] = []
            for _ in range(20):
                frame = await asyncio.wait_for(anext(sse_gen), timeout=1.0)
                collected_frames.append(frame)
                if "¡Hola!" in frame:
                    break
            joined_sse = "\n".join(collected_frames)
            assert "¡Hola!" in joined_sse

            # 4. Reenviar con la misma idempotency_key -> duplicate, NO genera tercera burbuja
            dup_resp = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": phone,
                    "text": "hola",
                    "idempotency_key": idem_key,
                },
            )
            assert dup_resp.status_code == 200
            assert dup_resp.json()["status"] == "duplicate"

            hist_after_dup = await client.get("/sim/messages", params={"chat_id": chat_id})
            assert len(hist_after_dup.json()["messages"]) == 2
    finally:
        await sse_gen.aclose()
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM sim_messages WHERE tenant_id = %s AND chat_id = %s",
                (tenant_id, chat_id),
            )
            if trace_id:
                await cur.execute("DELETE FROM turn_traces WHERE trace_id = %s", (trace_id,))
            await cur.execute(
                """
                DELETE FROM outbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (chat_id,),
            )
            await cur.execute(
                """
                DELETE FROM inbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (chat_id,),
            )
            await cur.execute(
                "DELETE FROM conversations WHERE external_conversation_id = %s",
                (chat_id,),
            )
            await cur.execute(
                "DELETE FROM customers WHERE phone_number = %s",
                (phone,),
            )
            await cur.execute(
                "DELETE FROM webhook_idempotency WHERE tenant_id = %s AND idempotency_key = %s",
                (tenant_id, idem_key),
            )
            await conn.commit()
        get_settings.cache_clear()
