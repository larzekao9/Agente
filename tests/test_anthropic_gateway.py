"""Conexión con Claude, con un cliente simulado (sin clave ni red)."""

from types import SimpleNamespace
from typing import Any

import anthropic
import pytest

from nova.config import Settings
from nova.infra.models_gateway import (
    AnthropicGateway,
    ChatMessage,
    ModelUnavailableError,
    get_model_gateway,
)

SETTINGS = Settings(_env_file=None, model_provider="anthropic", ollama_fallback_model="")
MESSAGES = [
    ChatMessage(role="system", content="Eres un vendedor."),
    ChatMessage(role="user", content="hola"),
]


class FakeClaude:
    def __init__(self, text: str = "", stop: str = "end_turn", error: bool = False) -> None:
        self.text, self.stop, self.error = text, stop, error
        self.sent: dict[str, Any] = {}
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.sent = kwargs
        if self.error:
            raise anthropic.AnthropicError("sin conexión")
        return SimpleNamespace(
            stop_reason=self.stop,
            content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )


def _gateway(fake: FakeClaude) -> AnthropicGateway:
    claude: Any = fake
    return AnthropicGateway(SETTINGS, claude=claude)


def test_the_provider_setting_picks_claude() -> None:
    assert isinstance(get_model_gateway(SETTINGS), AnthropicGateway)


async def test_system_goes_apart_and_no_temperature() -> None:
    fake = FakeClaude("¡Hola!")
    reply = await _gateway(fake).chat(MESSAGES, temperature=0.5)
    assert reply.content == "¡Hola!"
    assert reply.model_used == "claude-haiku-5-5"
    assert (reply.prompt_tokens, reply.completion_tokens) == (10, 5)
    assert fake.sent["system"] == "Eres un vendedor."
    assert fake.sent["messages"] == [{"role": "user", "content": "hola"}]
    assert "temperature" not in fake.sent


async def test_json_wrapped_in_a_code_block() -> None:
    fake = FakeClaude('```json\n{"acciones": []}\n```')
    reply = await _gateway(fake).chat(MESSAGES, json_mode=True)
    assert reply.content == '{"acciones": []}'


@pytest.mark.parametrize(
    "fake", [FakeClaude(error=True), FakeClaude("no", stop="refusal"), FakeClaude("")]
)
async def test_failures_reach_the_fixed_replies(fake: FakeClaude) -> None:
    with pytest.raises(ModelUnavailableError):
        await _gateway(fake).chat(MESSAGES)
