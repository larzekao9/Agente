"""Cuenta los tokens que gasta un turno, sea cual sea el proveedor del modelo."""

from typing import Any

from nova.infra.models_gateway import ChatMessage, ChatResponse, ModelGateway


class TokenMeter:
    def __init__(self, inner: ModelGateway) -> None:
        self._inner = inner
        self.prompt_tokens = 0
        self.completion_tokens = 0

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        response = await self._inner.chat(messages, **kwargs)
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
