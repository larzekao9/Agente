"""Capa 6: Gateway de modelos (D3) con interfaz fija, cadena de respaldo y Ollama local."""

import asyncio
import time
from typing import Any, Literal, Protocol

import anthropic
import httpx
import structlog
from pydantic import BaseModel

from nova.config import Settings, get_settings

logger = structlog.get_logger(__name__)


class ModelUnavailableError(RuntimeError):
    """Error lanzado cuando todos los modelos de la cadena de respaldo fallan."""


class ChatMessage(BaseModel):
    """Mensaje normalizado para llamadas al gateway de modelos."""

    role: Literal["system", "user", "assistant"]
    content: str


class ChatResponse(BaseModel):
    """Respuesta estructurada de una llamada de chat al gateway."""

    content: str
    model_used: str
    used_fallback: bool = False
    fallback_reason: str | None = None
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ModelGateway(Protocol):
    """Contrato fijo del gateway de modelos (Ollama local o proveedor alojado)."""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        """Ejecuta una llamada de chat con respaldo automático si allow_fallback=True."""
        ...

    async def embed(self, text: str) -> list[float]:
        """Genera un vector de embedding para el texto dado."""
        ...

    async def health(self) -> bool:
        """Verifica si el proveedor de modelos responde."""
        ...


class OllamaGateway:
    """Implementación local del gateway usando la API HTTP de Ollama.

    Aplica obligatoriamente num_ctx y keep_alive (§8) y cadena de respaldo
    primario -> respaldo ante timeout, 503 o error de red.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._base_url = self._settings.ollama_base_url.rstrip("/")
        self._client = client

    async def _call_chat_once(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        json_mode: bool,
    ) -> ChatResponse:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [m.model_dump() for m in messages],
            "stream": False,
            "keep_alive": self._settings.ollama_keep_alive,
            "options": {
                "num_ctx": self._settings.ollama_num_ctx,
                "temperature": temperature,
            },
        }
        if json_mode:
            payload["format"] = "json"
            # Tope contra los bucles del modelo: una respuesta normal ocupa decenas de tokens.
            payload["options"]["num_predict"] = 700
        # Desactivar bloque <think> en modelos Qwen3 para mantener respuestas limpias y rápidas
        if model.startswith("qwen3"):
            payload["think"] = False

        t0 = time.perf_counter()
        owns_client = self._client is None
        http_client = self._client or httpx.AsyncClient(
            timeout=self._settings.ollama_timeout_seconds
        )
        try:
            response = await http_client.post(f"{self._base_url}/api/chat", json=payload)
            response.raise_for_status()
            data = response.json()
        finally:
            if owns_client:
                await http_client.aclose()

        latency_ms = int((time.perf_counter() - t0) * 1000)
        message_obj = data.get("message") if isinstance(data, dict) else None
        if not isinstance(message_obj, dict) or not isinstance(message_obj.get("content"), str):
            raise RuntimeError(f"Respuesta inesperada de Ollama /api/chat: {data}")

        content = message_obj["content"].strip()
        return ChatResponse(
            content=content,
            model_used=model,
            latency_ms=latency_ms,
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
        )

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        """Ejecuta chat con cadena de respaldo: primario -> respaldo -> ModelUnavailableError."""
        primary_model = model or self._settings.ollama_chat_model
        fallback_model = self._settings.ollama_fallback_model

        try:
            return await self._call_chat_once(
                model=primary_model,
                messages=messages,
                temperature=temperature,
                json_mode=json_mode,
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as primary_exc:
            if not allow_fallback or not fallback_model or fallback_model == primary_model:
                logger.warning(
                    "model_gateway_failed_no_fallback",
                    model=primary_model,
                    error=str(primary_exc),
                )
                raise ModelUnavailableError(
                    f"Modelo {primary_model} no disponible: {primary_exc}"
                ) from primary_exc

            logger.warning(
                "model_gateway_fallback_triggered",
                primary_model=primary_model,
                fallback_model=fallback_model,
                reason=str(primary_exc),
            )
            try:
                fb_resp = await self._call_chat_once(
                    model=fallback_model,
                    messages=messages,
                    temperature=temperature,
                    json_mode=json_mode,
                )
                return fb_resp.model_copy(
                    update={
                        "used_fallback": True,
                        "fallback_reason": str(primary_exc),
                    }
                )
            except (httpx.HTTPError, RuntimeError, ValueError) as fb_exc:
                logger.error(
                    "model_gateway_all_models_failed",
                    primary_model=primary_model,
                    fallback_model=fallback_model,
                    error=str(fb_exc),
                )
                raise ModelUnavailableError(
                    f"Fallaron primario ({primary_model}) y respaldo ({fallback_model}): {fb_exc}"
                ) from fb_exc

    async def embed(self, text: str) -> list[float]:
        """Genera embedding usando /api/embed con keep_alive configurado."""
        payload = {
            "model": self._settings.ollama_embedding_model,
            "input": text,
            "keep_alive": self._settings.ollama_keep_alive,
        }
        owns_client = self._client is None
        http_client = self._client or httpx.AsyncClient(timeout=60.0)
        try:
            response = await http_client.post(f"{self._base_url}/api/embed", json=payload)
            response.raise_for_status()
            data = response.json()
        finally:
            if owns_client:
                await http_client.aclose()

        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list) or not embeddings:
            raise RuntimeError(f"Respuesta inesperada de Ollama /api/embed: {data}")

        vector = embeddings[0]
        if not isinstance(vector, list):
            raise RuntimeError("El embedding devuelto por Ollama no es una lista de floats")

        return [float(x) for x in vector]

    async def health(self) -> bool:
        """Comprueba que Ollama esté activo consultando /api/tags."""
        try:
            owns_client = self._client is None
            http_client = self._client or httpx.AsyncClient(timeout=5.0)
            try:
                response = await http_client.get(f"{self._base_url}/api/tags")
                return response.status_code == 200
            finally:
                if owns_client:
                    await http_client.aclose()
        except httpx.HTTPError:
            return False


class HostedGateway(OllamaGateway):
    """Chat contra una API compatible con OpenAI. Los embeddings siguen en Ollama."""

    async def _call_chat_once(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        json_mode: bool,
    ) -> ChatResponse:
        cfg = self._settings
        # El código pide por el nombre local; aquí se traduce al del proveedor.
        light = model == cfg.ollama_router_model and cfg.hosted_router_model
        chosen = cfg.hosted_router_model if light else cfg.hosted_model
        payload: dict[str, Any] = {
            "model": chosen,
            "messages": [m.model_dump() for m in messages],
            "temperature": temperature,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        t0 = time.perf_counter()
        owns_client = self._client is None
        http_client = self._client or httpx.AsyncClient(timeout=cfg.ollama_timeout_seconds)
        try:
            response = await http_client.post(
                f"{cfg.hosted_base_url.rstrip('/')}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {cfg.hosted_api_key.get_secret_value()}"},
            )
            response.raise_for_status()
            data = response.json()
        finally:
            if owns_client:
                await http_client.aclose()

        try:
            content = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise RuntimeError("Respuesta inesperada del proveedor de modelos") from exc
        usage = data.get("usage") or {}
        return ChatResponse(
            content=content,
            model_used=chosen,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )

    async def health(self) -> bool:
        cfg = self._settings
        return bool(cfg.hosted_base_url and cfg.hosted_model)


_JSON_ONLY = "Responde SOLO con el objeto JSON pedido, sin texto antes ni después."


class AnthropicGateway(OllamaGateway):
    """Chat con Claude por la librería oficial. Los embeddings siguen en Ollama."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        claude: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        super().__init__(settings, client=client)
        self._claude = claude
        self._slots = asyncio.Semaphore(max(1, self._settings.anthropic_max_concurrent))

    def _claude_client(self) -> anthropic.AsyncAnthropic:
        if self._claude is None:
            # Sin clave en la configuración, la librería busca sus propias credenciales.
            self._claude = anthropic.AsyncAnthropic(
                api_key=self._settings.anthropic_api_key.get_secret_value() or None,
                base_url=self._settings.anthropic_base_url or None,
                timeout=self._settings.ollama_timeout_seconds,
                max_retries=3,
            )
        return self._claude

    async def _call_chat_once(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        json_mode: bool,
    ) -> ChatResponse:
        # `temperature` no se envía: estos modelos la rechazan.
        chosen = self._settings.anthropic_model
        system = [m.content for m in messages if m.role == "system"]
        if json_mode:
            system.append(_JSON_ONLY)
        turns: list[Any] = [m.model_dump() for m in messages if m.role != "system"]

        t0 = time.perf_counter()
        try:
            async with self._slots:
                resp = await self._claude_client().messages.create(
                    model=chosen,
                    max_tokens=1024,
                    thinking={"type": "disabled"},
                    system="\n\n".join(system),
                    messages=turns,
                )
        except (anthropic.AnthropicError, TypeError) as exc:
            # TypeError: la librería no encontró ninguna credencial.
            raise RuntimeError(f"Claude no disponible: {type(exc).__name__}") from exc

        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude rechazó el mensaje")
        content = "".join(b.text for b in resp.content if b.type == "text").strip()
        if json_mode:
            # Puede venir envuelto en ```json … ```.
            start, end = content.find("{"), content.rfind("}")
            content = content[start : end + 1] if 0 <= start < end else ""
        if not content:
            raise RuntimeError("Claude devolvió una respuesta vacía")
        return ChatResponse(
            content=content,
            model_used=chosen,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            prompt_tokens=resp.usage.input_tokens,
            completion_tokens=resp.usage.output_tokens,
        )

    async def tool_turn(
        self,
        *,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1500,
    ) -> Any:
        """Una vuelta de Claude con herramientas. Devuelve el mensaje tal cual (con sus bloques)."""
        try:
            async with self._slots:
                return await self._claude_client().messages.create(  # type: ignore[call-overload]
                    model=self._settings.anthropic_model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=messages,
                    tools=tools,
                    thinking={"type": "disabled"},
                    output_config={"effort": "low"},
                )
        except (anthropic.AnthropicError, TypeError) as exc:
            raise RuntimeError(f"Claude no disponible: {type(exc).__name__}") from exc

    async def health(self) -> bool:
        return bool(self._settings.anthropic_model)


def get_model_gateway(settings: Settings | None = None) -> ModelGateway:
    """Factory del gateway de modelos según configuración."""
    cfg = settings or get_settings()
    if cfg.model_provider == "ollama":
        return OllamaGateway(cfg)
    if cfg.model_provider == "anthropic":
        return AnthropicGateway(cfg)
    return HostedGateway(cfg)
