"""Cuenta los tokens que gasta un turno, sea cual sea el proveedor del modelo."""

import asyncio
from typing import Any, cast

from nova.infra.models_gateway import (
    ChatMessage,
    ChatResponse,
    ModelGateway,
    ModelUnavailableError,
)
from nova.ops.turn_stats import step, time_left


class TokenMeter:
    def __init__(self, inner: ModelGateway) -> None:
        self._inner = inner
        self.prompt_tokens = 0
        self.completion_tokens = 0

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        with step("modelo") as entry:
            left = time_left()
            if left == 0:
                raise ModelUnavailableError("El turno se quedó sin tiempo")
            try:
                response = await asyncio.wait_for(self._inner.chat(messages, **kwargs), left)
            except TimeoutError as exc:
                raise ModelUnavailableError("El turno se quedó sin tiempo") from exc
            entry["tokens_entrada"] = response.prompt_tokens
            entry["tokens_salida"] = response.completion_tokens
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        return response

    async def tool_turn(self, **kwargs: Any) -> Any:
        """Una vuelta con herramientas de Claude, contando sus tokens igual que `chat`."""
        with step("modelo", "herramientas") as entry:
            left = time_left()
            if left == 0:
                raise ModelUnavailableError("El turno se quedó sin tiempo")
            try:
                turn = cast(Any, self._inner).tool_turn
                response = await asyncio.wait_for(turn(**kwargs), left)
            except TimeoutError as exc:
                raise ModelUnavailableError("El turno se quedó sin tiempo") from exc
            usage = response.usage
            entry["tokens_entrada"] = usage.input_tokens
            entry["tokens_salida"] = usage.output_tokens
        self.prompt_tokens += usage.input_tokens
        self.completion_tokens += usage.output_tokens
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
