"""Pruebas sin red del contrato Responses API."""

import json
from typing import Any

import httpx
import pytest

from nova.infra.responses_client import (
    ResponsesClient,
    ResponsesError,
    image_message,
    response_text,
)

BASE = "https://router.example.test"
KEY = "test-only-key"


def completed(text: str) -> dict[str, Any]:
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            },
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


@pytest.mark.asyncio
async def test_json_request_and_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == BASE + "/responses"
        assert request.headers["Authorization"] == "Bearer " + KEY
        payload = json.loads(request.content)
        assert payload["model"] == "model-test"
        assert payload["store"] is False
        assert payload["stream"] is False
        assert payload["text"]["format"]["type"] == "json_object"
        assert "tools" not in payload
        return httpx.Response(200, json=completed('{"ok": true}'))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ResponsesClient(BASE, KEY, client=http)
        result = await client.respond(
            "model-test", [{"role": "user", "content": "JSON por favor"}], json_mode=True
        )
    assert json.loads(response_text(result)) == {"ok": True}
    assert result["usage"]["input_tokens"] == 10


@pytest.mark.parametrize("status", [401, 429, 503, 302])
@pytest.mark.asyncio
async def test_errors_do_not_expose_body_or_follow_redirect(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "router.example.test"
        return httpx.Response(
            status, text=KEY + " private data", headers={"location": "https://other.test"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ResponsesClient(BASE, KEY, client=http)
        with pytest.raises(ResponsesError, match=f"HTTP {status}") as exc:
            await client.respond("model-test", [{"role": "user", "content": "hola"}])
        assert KEY not in str(exc.value)
        assert "private data" not in str(exc.value)


@pytest.mark.parametrize(
    "data",
    [
        {"status": "incomplete", "output": []},
        completed(""),
        completed("no es JSON"),
        completed("[]"),
        {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "refusal"}]}],
        },
    ],
)
@pytest.mark.asyncio
async def test_reject_bad_or_partial_json(data: dict[str, Any]) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data))
    ) as http:
        client = ResponsesClient(BASE, KEY, client=http)
        with pytest.raises(ResponsesError):
            await client.respond(
                "model-test", [{"role": "user", "content": "JSON"}], json_mode=True
            )


@pytest.mark.asyncio
async def test_transport_failure_is_sanitized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(KEY, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ResponsesClient(BASE, KEY, client=http)
        with pytest.raises(ResponsesError, match="ReadTimeout") as exc:
            await client.models()
        assert KEY not in str(exc.value)


@pytest.mark.asyncio
async def test_vision_and_embedding_payloads() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path == "/embeddings":
            assert payload["input"] == "texto sintético"
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        image = payload["input"][0]["content"][1]
        assert image["image_url"] == "data:image/png;base64,YWJj"
        return httpx.Response(200, json=completed("imagen"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ResponsesClient(BASE, KEY, client=http)
        result = await client.respond(
            "vision-test", [image_message("Describe", b"abc", "image/png")]
        )
        assert response_text(result) == "imagen"
        assert await client.embed("embedding-test", "texto sintético") == [0.1, 0.2]


@pytest.mark.parametrize(
    "url", ["http://router.test", "https://a:b@router.test", "https://a.test?q=x"]
)
def test_reject_unsafe_base_url(url: str) -> None:
    with pytest.raises(ValueError):
        ResponsesClient(url, KEY)
