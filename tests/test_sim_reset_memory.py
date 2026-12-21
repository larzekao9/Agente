"""Prueba del botón y endpoint POST /sim/chats/{chat_id}/reset (borrar memoria de cero)."""

from __future__ import annotations

import uuid

import httpx
import pytest

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.main import create_app


class _SimFastStub:
    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        return ChatResponse(content="¡Hola! ¿En qué te ayudo?", model_used="stub")


@pytest.mark.integration
async def test_sim_reset_memory_button_and_endpoint_wipes_conversation_completely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", "sim_reset_secret_123456")
    monkeypatch.setenv("KAPSO_API_KEY", "sim_reset_key")
    monkeypatch.setenv("KAPSO_PHONE_NUMBER_ID", "sim_phone_reset")
    monkeypatch.setenv("ARM_API_KEY", "")
    get_settings.cache_clear()

    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    chat_id = f"sim_reset_{uuid.uuid4().hex[:8]}"
    phone = f"+5917{str(uuid.uuid4().int)[:7]}"

    app = create_app(settings)
    app.state.sim_model_gateway = _SimFastStub()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sim.test") as client:
        # 1. La UI incluye el botón de borrar memoria
        html_resp = await client.get("/sim")
        assert html_resp.status_code == 200
        assert "resetActiveChat()" in html_resp.text
        assert "Borrar memoria" in html_resp.text

        # 2. Enviar un mensaje para poblar conversación, mensajes y trazas
        send_resp = await client.post(
            "/sim/send",
            json={
                "chat_id": chat_id,
                "phone_number": phone,
                "display_name": "Cliente Reset",
                "message_type": "text",
                "text": "hola",
            },
        )
        assert send_resp.status_code == 200

        # 3. Llamar al botón/endpoint de borrar memoria
        reset_resp = await client.post(f"/sim/chats/{chat_id}/reset")
        assert reset_resp.status_code == 200
        body = reset_resp.json()
        assert body["status"] == "reset"
        assert body["conversation_deleted"] is True
        assert body["sim_messages_deleted"] >= 1

        # 4. Verificar que no quedan mensajes ni conversación en la BD
        msgs_resp = await client.get("/sim/messages", params={"chat_id": chat_id})
        assert msgs_resp.status_code == 200
        assert msgs_resp.json()["messages"] == []

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM conversations "
                "WHERE tenant_id = %s AND external_conversation_id = %s",
                (tenant_id, chat_id),
            )
            assert await cur.fetchone() is None
            await cur.execute(
                "DELETE FROM customers WHERE tenant_id = %s AND phone_number = %s",
                (tenant_id, phone),
            )
        await conn.commit()
    get_settings.cache_clear()
