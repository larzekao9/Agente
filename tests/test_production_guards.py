"""Lo que no debe quedar abierto al publicar el agente."""

import pytest
from fastapi.testclient import TestClient

from nova.config import Settings
from nova.main import create_app


def test_production_does_not_start_without_secrets() -> None:
    with pytest.raises(RuntimeError, match="KAPSO_WEBHOOK_SECRET"):
        create_app(Settings(_env_file=None, nova_env="production"))


def test_production_requires_anthropic_api_key() -> None:
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        create_app(
            Settings(
                _env_file=None,
                nova_env="production",
                kapso_api_key="k",
                kapso_webhook_secret="w",
                arm_api_key="a",
                arm_events_secret="e",
            )
        )


def test_production_hides_simulator_and_docs() -> None:
    settings = Settings(
        _env_file=None,
        nova_env="production",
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
