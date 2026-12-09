"""Capa 6: Gateway de modelos (D3) con interfaz fija e implementación Ollama local."""

from typing import Protocol

import httpx

from nova.config import Settings, get_settings


class ModelGateway(Protocol):
    """Contrato fijo del gateway de modelos (Ollama local o proveedor alojado)."""

    async def embed(self, text: str) -> list[float]:
        """Genera un vector de embedding para el texto dado."""
        ...

    async def health(self) -> bool:
        """Verifica si el proveedor de modelos responde."""
        ...


class OllamaGateway:
    """Implementación local del gateway usando la API HTTP de Ollama."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._base_url = self._settings.ollama_base_url.rstrip("/")

    async def embed(self, text: str) -> list[float]:
        """Genera embedding usando /api/embed con keep_alive configurado."""
        payload = {
            "model": self._settings.ollama_embedding_model,
            "input": text,
            "keep_alive": self._settings.ollama_keep_alive,
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(f"{self._base_url}/api/embed", json=payload)
            response.raise_for_status()
            data = response.json()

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
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self._base_url}/api/tags")
                return response.status_code == 200
        except httpx.HTTPError:
            return False


def get_model_gateway(settings: Settings | None = None) -> ModelGateway:
    """Factory del gateway de modelos según configuración."""
    cfg = settings or get_settings()
    if cfg.model_provider == "ollama":
        return OllamaGateway(cfg)
    raise NotImplementedError(f"Proveedor de modelos no implementado aún: {cfg.model_provider}")
