"""Cliente Responses API independiente de Ollama.

No activa el proveedor en el runtime: primero se valida el contrato del router.
Sin herramientas, sin reintentos implícitos, sin logs de cuerpos ni credenciales.
"""

import base64
import json
from typing import Any

import httpx


class ResponsesError(RuntimeError):
    """Error seguro del proveedor: no incluye contenido ni secretos."""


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
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError("La URL del router debe ser HTTPS sin credenciales ni query")
        if not api_key.strip():
            raise ValueError("Falta la API key del router")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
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
        data = await self.request("POST", "/responses", payload)
        # Nunca aceptar una respuesta parcial, rechazada o sin salida textual.
        if data.get("status") != "completed" or data.get("error"):
            raise ResponsesError("Respuesta no completada por el router")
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
        import math

        if not model.strip():
            raise ValueError("Falta modelo de embeddings")
        data = await self.request("POST", "/embeddings", {"model": model, "input": text})
        try:
            values = data["data"][0]["embedding"]
            if not isinstance(values, list) or not values:
                raise ValueError
            if any(
                isinstance(x, bool) or not isinstance(x, (float, int)) for x in values
            ):
                raise ValueError
            result = [float(x) for x in values]
            if not all(math.isfinite(x) for x in result):
                raise ValueError
            return result
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            raise ResponsesError("Embedding inválido del router") from None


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
