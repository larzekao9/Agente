"""Ollama local por Responses API, sin red."""

import json
from typing import Any

import httpx
import pytest

from nova.config import Settings
from nova.infra.responses_client import ResponsesClient, response_text
from nova.main import missing_secrets

LOCAL = "http://127.0.0.1:11434/v1"


def completed(text: str) -> dict[str, Any]:
    content = [{"type": "output_text", "text": text}]
    return {"status": "completed", "output": [{"type": "message", "content": content}]}


@pytest.mark.parametrize("url", ["http://router.example.test", "http://192.168.1.5:11434/v1"])
def test_plain_http_is_only_for_this_machine(url: str) -> None:
    with pytest.raises(ValueError):
        ResponsesClient(url, "key")


def test_external_router_still_needs_a_key() -> None:
    with pytest.raises(ValueError):
        ResponsesClient("https://router.example.test", "")


@pytest.mark.asyncio
async def test_the_real_key_never_reaches_a_local_port() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == LOCAL + "/responses"
        assert request.headers["Authorization"] == "Bearer ollama"
        assert json.loads(request.content)["reasoning"] == {"effort": "none"}
        return httpx.Response(200, json=completed('```json\n{"ok": true}\n```'))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ResponsesClient(LOCAL, "clave-real-del-router", client=http)
        data = await client.respond("m", [{"role": "user", "content": "JSON"}], json_mode=True)
    assert json.loads(response_text(data)) == {"ok": True}


def test_local_responses_does_not_require_a_key_in_production() -> None:
    cfg = Settings(
        _env_file=None,
        nova_env="production",
        model_provider="responses",
        hosted_base_url=LOCAL,
        hosted_model="qwen3:8b",
    )
    assert "HOSTED_API_KEY" not in missing_secrets(cfg)
