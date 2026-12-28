"""Lo que no debe quedar abierto al publicar el agente."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from nova.config import Settings
from nova.infra.models_gateway import ChatMessage, HostedGateway
from nova.main import create_app


def test_production_does_not_start_without_secrets() -> None:
    with pytest.raises(RuntimeError, match="KAPSO_WEBHOOK_SECRET"):
        create_app(
            Settings(
                _env_file=None,
                nova_env="production",
                agent_mode="herramientas",
                model_provider="anthropic",
            )
        )


def test_production_hides_simulator_and_docs() -> None:
    settings = Settings(
        _env_file=None,
        nova_env="production",
        agent_mode="herramientas",
        model_provider="anthropic",
        anthropic_api_key="c",
        kapso_api_key="k",
        kapso_webhook_secret="w",
        arm_api_key="a",
        arm_events_secret="e",
    )
    client = TestClient(create_app(settings))
    for path in ("/sim", "/sim/chats", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_simulator_is_not_reachable_through_a_public_host() -> None:
    client = TestClient(create_app(Settings(_env_file=None, nova_env="development")))
    response = client.get("/sim/chats", headers={"host": "algo.trycloudflare.com"})
    assert response.status_code == 404


async def test_hosted_model_uses_the_provider_names_and_key() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": " hola "}}]})

    settings = Settings(
        _env_file=None,
        model_provider="hosted",
        hosted_base_url="https://proveedor.test/v1/",
        hosted_api_key="clave",
        hosted_model="grande",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        gateway = HostedGateway(settings, client=client)
        reply = await gateway.chat([ChatMessage(role="user", content="hola")], json_mode=True)
    assert (reply.content, reply.model_used) == ("hola", "grande")
    assert str(seen[0].url) == "https://proveedor.test/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer clave"
    assert json.loads(seen[0].content)["response_format"] == {"type": "json_object"}
