"""Capa 1: Adaptador saliente de WhatsApp vía API de Kapso."""

import base64
import re
from typing import Any

import httpx

from nova.channel.models import (
    ChannelSendError,
    InteractiveButton,
    InteractiveListSection,
)
from nova.config import Settings, get_settings

# WhatsApp descarga las imágenes por `link` desde internet: estas direcciones no las alcanza.
_SIN_INTERNET = re.compile(
    r"^https?://(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|\[::1\])",
    re.IGNORECASE,
)
MAX_BYTES_IMAGEN = 5 * 1024 * 1024  # límite de WhatsApp para imágenes


class KapsoAdapter:
    """Implementación de ChannelAdapter para enviar mensajes mediante Kapso."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._base_url = self._settings.kapso_api_base_url.rstrip("/")
        self._phone_number_id = self._settings.kapso_phone_number_id
        self._api_key = self._settings.kapso_api_key.get_secret_value()
        self._client = client

    def _messages_url(self) -> str:
        if not self._phone_number_id:
            raise ChannelSendError("sin_numero", error_code="sin_numero")
        return f"{self._base_url}/meta/whatsapp/v21.0/{self._phone_number_id}/messages"

    async def _post_message(self, payload: dict[str, Any]) -> str:
        headers = {
            "X-API-Key": self._api_key,
            "Content-Type": "application/json",
        }
        owns_client = self._client is None
        http_client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            response = await http_client.post(
                self._messages_url(),
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ChannelSendError(f"Error de red enviando a Kapso: {exc}") from exc
        finally:
            if owns_client:
                await http_client.aclose()

        if response.status_code >= 400:
            error_code: str | None = None
            error_msg = response.text
            try:
                body = response.json()
                err = body.get("error") if isinstance(body, dict) else None
                if isinstance(err, dict):
                    raw_code = err.get("code")
                    error_code = str(raw_code) if raw_code is not None else None
                    error_msg = str(err.get("message") or error_msg)
            except ValueError:
                pass
            raise ChannelSendError(
                f"Kapso rechazó el envío ({response.status_code}): {error_msg}",
                error_code=error_code,
                status_code=response.status_code,
            )

        data = response.json()
        messages = data.get("messages") if isinstance(data, dict) else None
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            msg_id = messages[0].get("id")
            if msg_id:
                return str(msg_id)
        return str(data.get("id", "unknown"))

    async def marcar_leido_y_escribiendo(self, message_id: str) -> None:
        """Marca el mensaje del cliente como leído (✓✓ azul) y muestra «escribiendo…».

        WhatsApp quita el indicador al llegar la respuesta o a los 25 s. Es solo una señal para el
        cliente: si falla, no pasa nada (el turno sigue igual).
        """
        if self._es_simulador() or not self._phone_number_id:
            return  # simulador o sin número: no se llama a Kapso
        await self._post_message(
            {
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": message_id,
                "typing_indicator": {"type": "text"},
            }
        )

    def _es_simulador(self) -> bool:
        """El simulador de Nova imita Kapso pero no la subida de archivos: ahí va link o base64."""
        return "/sim/" in self._base_url

    def _destino(self, recipient: str) -> dict[str, str]:
        """Teléfono usa `to`; BSUID sin teléfono usa `recipient`. El simulador siempre usa `to`."""
        if self._es_simulador() or re.fullmatch(r"\+?\d{6,15}", recipient.strip()):
            return {"to": recipient}
        return {"recipient": recipient}

    async def _bajar_imagen(self, url: str) -> tuple[bytes, str]:
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as http:
                resp = await http.get(url)
        except httpx.HTTPError as exc:
            raise ChannelSendError(f"No se pudo leer la imagen {url}: {exc}") from exc
        tipo = resp.headers.get("content-type", "").split(";")[0].strip()
        if resp.status_code >= 400 or not tipo.startswith("image/"):
            raise ChannelSendError(f"La imagen {url} no está disponible ({resp.status_code})")
        if len(resp.content) > MAX_BYTES_IMAGEN:
            raise ChannelSendError("La imagen supera los 5 MB que admite WhatsApp")
        return resp.content, tipo

    async def _subir_imagen(self, datos: bytes, mime: str) -> str:
        """Sube la imagen a WhatsApp (proxy de Meta en Kapso) y devuelve su id de medio."""
        if not self._phone_number_id:
            raise ChannelSendError("sin_numero", error_code="sin_numero")
        url = f"{self._base_url}/meta/whatsapp/v21.0/{self._phone_number_id}/media"
        extension = mime.split("/")[-1] or "png"
        owns_client = self._client is None
        http_client = self._client or httpx.AsyncClient(timeout=30.0)
        try:
            response = await http_client.post(
                url,
                headers={"X-API-Key": self._api_key},
                data={"messaging_product": "whatsapp", "type": mime},
                files={"file": (f"imagen.{extension}", datos, mime)},
            )
        except httpx.HTTPError as exc:
            raise ChannelSendError(f"Error de red subiendo la imagen a Kapso: {exc}") from exc
        finally:
            if owns_client:
                await http_client.aclose()
        if response.status_code >= 400:
            raise ChannelSendError(
                f"Kapso rechazó la imagen ({response.status_code}): {response.text[:300]}",
                status_code=response.status_code,
            )
        media_id = (response.json() or {}).get("id")
        if not media_id:
            raise ChannelSendError("Kapso no devolvió el id de la imagen subida")
        return str(media_id)

    async def _imagen(
        self, *, image_url: str | None, image_base64: str | None, mime_type: str
    ) -> dict[str, Any]:
        """Cómo nombrar la imagen en el mensaje: `id` si hay que subirla, si no `link`.

        WhatsApp no acepta base64 en el mensaje ni ve localhost: esas se suben antes.
        """
        if not self._es_simulador() and (
            image_base64 and not image_url or (image_url and _SIN_INTERNET.match(image_url))
        ):
            if image_url:
                datos, mime_type = await self._bajar_imagen(image_url)
            else:
                datos = base64.b64decode(image_base64 or "")
            return {"id": await self._subir_imagen(datos, mime_type)}
        if image_url:
            return {"link": image_url}
        if image_base64:
            return {"base64": image_base64, "mime_type": mime_type}
        raise ValueError("Falta la imagen: image_url o image_base64")

    async def send_text(self, recipient: str, text: str) -> str:
        """Envía un mensaje de texto libre (solo dentro de la ventana de 24 h)."""
        payload = {
            "messaging_product": "whatsapp",
            **self._destino(recipient),
            "type": "text",
            "text": {"body": text},
        }
        return await self._post_message(payload)

    async def send_image(
        self,
        recipient: str,
        *,
        image_url: str | None = None,
        image_base64: str | None = None,
        mime_type: str = "image/png",
        caption: str | None = None,
    ) -> str:
        """Envía una imagen (por ejemplo el QR oficial de cobro) dentro de la ventana de 24 h."""
        image_obj = await self._imagen(
            image_url=image_url, image_base64=image_base64, mime_type=mime_type
        )
        if caption:
            image_obj["caption"] = caption
        payload = {
            "messaging_product": "whatsapp",
            **self._destino(recipient),
            "type": "image",
            "image": image_obj,
        }
        return await self._post_message(payload)

    async def send_buttons(
        self,
        recipient: str,
        body_text: str,
        buttons: list[InteractiveButton],
        header_image: dict[str, Any] | None = None,
    ) -> str:
        """Envía botones interactivos (máximo 3), con una foto de encabezado si se da."""
        if not buttons or len(buttons) > 3:
            raise ValueError("WhatsApp permite entre 1 y 3 botones interactivos")

        interactive: dict[str, Any] = {"type": "button", "body": {"text": body_text}}
        if header_image:
            imagen = await self._imagen(
                image_url=header_image.get("image_url"),
                image_base64=header_image.get("image_base64"),
                mime_type=str(header_image.get("mime_type") or "image/png"),
            )
            interactive["header"] = {"type": "image", "image": imagen}
        payload = {
            "messaging_product": "whatsapp",
            **self._destino(recipient),
            "type": "interactive",
            "interactive": {
                **interactive,
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {"id": btn.id, "title": btn.title},
                        }
                        for btn in buttons
                    ]
                },
            },
        }
        return await self._post_message(payload)

    async def send_list(
        self,
        recipient: str,
        body_text: str,
        button_text: str,
        sections: list[InteractiveListSection],
    ) -> str:
        """Envía una lista interactiva de WhatsApp (máx. 10 filas totales según Meta)."""
        total_rows = sum(len(s.rows) for s in sections)
        if not sections or total_rows == 0 or total_rows > 10:
            raise ValueError("WhatsApp permite entre 1 y 10 filas en listas interactivas")

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            **self._destino(recipient),
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": body_text},
                "action": {
                    "button": button_text[:20],
                    "sections": [
                        {
                            "title": sec.title,
                            "rows": [
                                {
                                    "id": r.id,
                                    "title": r.title,
                                    **({"description": r.description} if r.description else {}),
                                }
                                for r in sec.rows
                            ],
                        }
                        for sec in sections
                    ],
                },
            },
        }
        return await self._post_message(payload)

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "es",
        body_params: list[str] | None = None,
    ) -> str:
        """Envía una plantilla aprobada (permitida fuera de la ventana de 24 h)."""
        template_obj: dict[str, Any] = {
            "name": template_name,
            "language": {"code": language_code},
        }
        if body_params:
            template_obj["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": p} for p in body_params],
                }
            ]

        payload = {
            "messaging_product": "whatsapp",
            **self._destino(recipient),
            "type": "template",
            "template": template_obj,
        }
        return await self._post_message(payload)
