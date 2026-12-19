"""Contrato del nuevo modo Responses: sin Ollama ni red real."""

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from nova.config import Settings
from nova.execution.receipt_extractor import ResponsesVisionReceiptExtractor
from nova.infra.models_gateway import (
    ChatMessage,
    ModelUnavailableError,
    ResponsesGateway,
    get_model_gateway,
)

BASE = "https://router.example.test"
MESSAGES = [ChatMessage(role="user", content="JSON por favor")]


def config(**kwargs: Any) -> Settings:
    values: dict[str, Any] = {
        "model_provider": "responses",
        "hosted_base_url": BASE,
        "hosted_api_key": SecretStr("test-only"),
        "hosted_model": "primary",
        "hosted_router_model": "light",
        "hosted_vision_model": "vision",
        "hosted_fallback_model": "",
    }
    return Settings(_env_file=None, **(values | kwargs))


def answer(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": {"input_tokens": 11, "output_tokens": 4},
        },
    )


def test_factory_and_semantic_memory() -> None:
    cfg = config()
    assert isinstance(get_model_gateway(cfg), ResponsesGateway)
    assert not cfg.semantic_memory_enabled


@pytest.mark.asyncio
async def test_gateway_maps_legacy_model_names_and_counts_tokens() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == BASE + "/responses"
        assert request.headers["Authorization"] == "Bearer test-only"
        payload = json.loads(request.content)
        seen.append(payload["model"])
        assert payload["store"] is False
        assert "temperature" not in payload
        assert "options" not in payload
        return answer('{"ok": true}')

    cfg = config()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        gateway = ResponsesGateway(cfg, client=http)
        result = await gateway.chat(MESSAGES, model=cfg.ollama_chat_model, json_mode=True)
        assert result.model_used == "primary"
        assert result.prompt_tokens == 11 and result.completion_tokens == 4
        assert (await gateway.chat(MESSAGES, model=cfg.ollama_router_model)).model_used == "light"
        with pytest.raises(ModelUnavailableError, match="deshabilitada"):
            await gateway.embed("no debe llamar a la red")
    assert seen == ["primary", "light"]


@pytest.mark.asyncio
async def test_no_implicit_fallback_to_ollama() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(503, text="test-only")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        gateway = ResponsesGateway(config(), client=http)
        with pytest.raises(ModelUnavailableError) as exc:
            await gateway.chat(MESSAGES)
        assert "test-only" not in str(exc.value)
    assert seen == [BASE + "/responses"]


@pytest.mark.asyncio
async def test_explicit_remote_fallback() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "router.example.test"
        model = json.loads(request.content)["model"]
        seen.append(model)
        return httpx.Response(503) if model == "primary" else answer("hola")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        gateway = ResponsesGateway(config(hosted_fallback_model="backup"), client=http)
        result = await gateway.chat(MESSAGES)
        assert result.used_fallback and result.model_used == "backup"
        with pytest.raises(ModelUnavailableError):
            await gateway.chat(MESSAGES, allow_fallback=False)
    assert seen == ["primary", "backup", "primary"]


@pytest.mark.asyncio
async def test_vision_uses_same_router_and_does_not_send_tools() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == BASE + "/responses"
        payload = json.loads(request.content)
        assert payload["model"] == "vision"
        assert "tools" not in payload
        assert payload["text"]["format"]["type"] == "json_object"
        assert payload["input"][1]["content"][1]["image_url"].startswith("data:image/png;base64,")
        return answer('{"tipo":"producto","objeto":"candado"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        extractor = ResponsesVisionReceiptExtractor(config(), client=http)
        assert await extractor.product_in_photo(b"\x89PNG\r\n\x1a\nsynthetic") == "candado"
        with pytest.raises(ValueError, match="Formato"):
            await extractor.product_in_photo(b"not-an-image")
