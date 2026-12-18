"""The explicit no-ARM deployment cannot accidentally use the commerce adapter."""

import httpx
import pytest
from fastapi.testclient import TestClient

from nova.channel.tenants import arm_key_for_tenant
from nova.config import Settings
from nova.main import create_app
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.orchestration.turn_service import build_default_arm
from nova.sim.arm_dev import ArmDevError, list_negocios
from nova.sim.session import api_key_for
from tests.test_commerce_flow import StubGateway


def test_standalone_production_requires_channel_but_not_arm_secrets() -> None:
    cfg = Settings(
        _env_file=None,
        nova_env="production",
        arm_enabled=False,
        kapso_api_key="synthetic",
        kapso_webhook_secret="synthetic",
        arm_api_key="",
        arm_events_secret="",
        operation_keys="",
        operation_active_key="",
        model_provider="ollama",
    )
    app = create_app(cfg)
    client = TestClient(app)
    assert client.get("/health").json()["env"] == "production"
    assert client.post("/arm/events").status_code == 404
    assert client.post("/webhooks/kapso", content=b"{}").status_code == 401
    with pytest.raises(RuntimeError, match="ARM_API_KEY"):
        create_app(cfg.model_copy(update={"arm_enabled": True}))


async def test_standalone_ignores_credentials_and_injected_arm() -> None:
    cfg = Settings(_env_file=None, arm_enabled=False, arm_api_key="unused", arm_dev_token="unused")
    assert not arm_key_for_tenant(cfg, cfg.nova_default_tenant_id)
    assert not api_key_for(cfg.nova_default_tenant_id, cfg)
    assert build_default_arm(cfg, cfg.nova_default_tenant_id) is None

    def no_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError("ARM HTTP is disabled")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_http)) as client:
        with pytest.raises(ArmDevError, match="desactivada"):
            await list_negocios(cfg, client=client)

    class Forbidden:
        def __getattr__(self, name: str) -> object:
            raise AssertionError("ARM must not be invoked")

    graph = build_nova_graph(
        settings=cfg,
        gateway=StubGateway(),  # type: ignore[arg-type]
        arm=Forbidden(),  # type: ignore[arg-type]
    )
    result = await run_agent_turn(
        graph,
        tenant_id="standalone",
        conversation_id=1,
        customer_id=1,
        user_input="quiero comprar dos productos",
        resource_id="bsuid:synthetic",
        message_id="standalone-1",
    )
    assert result["model_used"] == "code:standalone"
    assert "ni registrar operaciones" in result["reply_text"]
    assert not result.get("arm_calls")
    assert not result.get("handoff_requested")
