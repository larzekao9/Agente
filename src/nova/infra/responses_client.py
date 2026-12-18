"""Cliente Responses API: router externo (HTTPS) u Ollama en esta misma máquina.

Sin herramientas, sin reintentos implícitos, sin logs de cuerpos ni credenciales.
A un destino local nunca se le manda la clave real.
"""

import base64
import json
import math
import re
from typing import Any

import httpx


class ResponsesError(RuntimeError):
    """Error seguro del proveedor: no incluye contenido ni secretos."""


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOCAL_KEY = "ollama"
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def is_local_url(base_url: str) -> bool:
    try:
        return httpx.URL(base_url).host in _LOCAL_HOSTS
    except (httpx.InvalidURL, TypeError):
        return False


class ResponsesClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        url = httpx.URL(base_url)
        self._local = is_local_url(base_url)
        allowed = ("https", "http") if self._local else ("https",)
        if url.scheme not in allowed or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError("La URL del router debe ser HTTPS (o local) sin credenciales ni query")
        if not self._local and not api_key.strip():
            raise ValueError("Falta la API key del router")
        self._base_url = base_url.rstrip("/")
        self._api_key = _LOCAL_KEY if self._local else api_key
        self._timeout = timeout
        self._client = client

    async def request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        # No aceptar URLs arbitrarias ni seguir redirecciones con el secreto.
        if path not in ("/models", "/responses", "/embeddings"):
            raise ValueError("Endpoint no permitido")
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            response = await client.request(
                method,
                self._base_url + path,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=payload,
                follow_redirects=False,
                timeout=self._timeout,
            )
            if not 200 <= response.status_code < 300:
                raise ResponsesError(f"Router HTTP {response.status_code} ({path})")
            try:
                data = response.json()
            except ValueError:
                raise ResponsesError(f"JSON inválido del router ({path})") from None
            if not isinstance(data, dict):
                raise ResponsesError(f"Formato inválido del router ({path})")
            return data
        except httpx.HTTPError as exc:
            raise ResponsesError(f"Fallo de transporte: {type(exc).__name__}") from None
        finally:
            if self._client is None:
                await client.aclose()

    async def respond(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        if not model.strip() or not messages:
            raise ValueError("Se requiere modelo y mensajes")
        payload: dict[str, Any] = {
            "model": model,
            "input": messages,
            "store": False,
            "stream": False,
        }
        if json_mode:
            payload["text"] = {"format": {"type": "json_object"}}
        if self._local:
            # Sin esto qwen3 «piensa» varios segundos en cada llamada.
            payload["reasoning"] = {"effort": "none"}
        data = await self.request("POST", "/responses", payload)
        # Nunca aceptar una respuesta parcial, rechazada o sin salida textual.
        if data.get("status") != "completed" or data.get("error"):
            raise ResponsesError("Respuesta no completada por el router")
        if json_mode and self._local:
            _unfence(data)
        content = response_text(data)
        if json_mode:
            try:
                parsed = json.loads(content)
            except ValueError:
                raise ResponsesError("El modelo no devolvió JSON válido") from None
            if not isinstance(parsed, dict):
                raise ResponsesError("El modelo no devolvió un objeto JSON")
        return data

    async def models(self) -> dict[str, Any]:
        return await self.request("GET", "/models")

    async def embed(self, model: str, text: str) -> list[float]:
        if not model.strip():
            raise ValueError("Falta modelo de embeddings")
        data = await self.request("POST", "/embeddings", {"model": model, "input": text})
        try:
            values = data["data"][0]["embedding"]
            if not isinstance(values, list) or not values:
                raise ValueError
            if any(isinstance(x, bool) or not isinstance(x, (float, int)) for x in values):
                raise ValueError
            result = [float(x) for x in values]
            if not all(math.isfinite(x) for x in result):
                raise ValueError
            return result
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            raise ResponsesError("Embedding inválido del router") from None


def _unfence(data: dict[str, Any]) -> None:
    """Ollama envuelve el JSON en ```: se quita para que todos lean JSON limpio."""
    for item in data.get("output") or []:
        for block in (item.get("content") or []) if isinstance(item, dict) else []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                block["text"] = _FENCE_RE.sub(r"\1", block["text"])


def response_text(data: dict[str, Any]) -> str:
    """Extrae texto de todos los mensajes de salida, sin exponer reasoning."""
    output = data.get("output")
    if not isinstance(output, list):
        raise ResponsesError("Falta output de Responses API")
    parts: list[str] = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("status") not in (None, "completed"):
            raise ResponsesError("Mensaje de salida incompleto")
        content = item.get("content")
        if not isinstance(content, list):
            raise ResponsesError("Contenido de salida inválido")
        for block in content:
            if not isinstance(block, dict):
                raise ResponsesError("Bloque de salida inválido")
            if block.get("type") == "refusal":
                raise ResponsesError("El modelo rechazó la solicitud")
            if block.get("type") == "output_text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
    result = "".join(parts).strip()
    if not result:
        raise ResponsesError("El modelo no devolvió texto")
    return result


def image_message(question: str, image: bytes, mime_type: str) -> dict[str, Any]:
    if mime_type not in ("image/png", "image/jpeg", "image/webp"):
        raise ValueError("Tipo de imagen no permitido")
    if not image or len(image) > 5 * 1024 * 1024:
        raise ValueError("Imagen vacía o mayor a 5 MiB")
    encoded = base64.b64encode(image).decode("ascii")
    return {
        "role": "user",
        "content": [
            {"type": "input_text", "text": question},
            {
                "type": "input_image",
                "image_url": f"data:{mime_type};base64,{encoded}",
                "detail": "auto",
            },
        ],
    }
