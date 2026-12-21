"""Contratos normalizados de canal (§10b: el núcleo no depende de Kapso)."""

from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class Attachment(BaseModel):
    """Adjunto normalizado de un mensaje entrante."""

    kind: Literal["image", "audio", "document", "video", "sticker"]
    url: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    filename: str | None = None
    transcription: str | None = None


class CustomerIdentity(BaseModel):
    """Identidad del cliente (H8: puede llegar sin teléfono, solo con BSUID)."""

    business_scoped_user_id: str | None = None
    phone_number: str | None = None
    display_name: str | None = None

    @property
    def canonical_key(self) -> str:
        """Clave estable para aislar conversaciones y datos del cliente."""
        if self.business_scoped_user_id:
            return f"bsuid:{self.business_scoped_user_id}"
        if self.phone_number:
            return f"phone:{self.phone_number}"
        raise ValueError("CustomerIdentity requiere business_scoped_user_id o phone_number")


MessageKind = Literal[
    "text",
    "interactive",
    "image",
    "audio",
    "document",
    "sticker",
    "video",
    "reaction",
    "location",
    "contacts",
    "unknown",
]


class NormalizedMessage(BaseModel):
    """Mensaje interno normalizado independiente del canal (Kapso, web, etc.)."""

    schema_version: int = 1
    tenant_id: str
    channel: Literal["whatsapp", "web", "instagram", "email"] = "whatsapp"
    external_message_id: str
    conversation_id: str
    idempotency_key: str
    message_type: MessageKind = "text"
    identity: CustomerIdentity
    text: str | None = None
    button_reply_id: str | None = None
    reply_to_message_id: str | None = None
    reaction_emoji: str | None = None
    reaction_target_id: str | None = None
    location_data: dict[str, Any] | None = None
    contacts_data: list[dict[str, Any]] | None = None
    attachments: list[Attachment] = Field(default_factory=list)
    received_at: datetime
    sequence_number: int | None = None


class InteractiveButton(BaseModel):
    """Botón interactivo (límite de Meta: máx. 3 botones, título <= 20 chars)."""

    id: str = Field(..., min_length=1, max_length=256)
    title: str = Field(..., min_length=1, max_length=20)


class InteractiveListRow(BaseModel):
    """Opción seleccionable dentro de una sección de lista interactiva de WhatsApp."""

    id: str = Field(..., min_length=1, max_length=200)
    title: str = Field(..., min_length=1, max_length=24)
    description: str | None = Field(default=None, max_length=72)


class InteractiveListSection(BaseModel):
    """Sección de una lista interactiva de WhatsApp (máx. 10 filas en total)."""

    title: str = Field(..., min_length=1, max_length=24)
    rows: list[InteractiveListRow] = Field(..., min_length=1, max_length=10)


class ChannelSendError(RuntimeError):
    """Error al enviar un mensaje por el canal externo."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


class ChannelAdapter(Protocol):
    """Contrato que todo adaptador de canal debe implementar."""

    async def send_text(self, recipient: str, text: str) -> str:
        """Envía texto libre y devuelve el ID externo del mensaje."""
        ...

    async def send_buttons(
        self,
        recipient: str,
        body_text: str,
        buttons: list[InteractiveButton],
        header_image: dict[str, Any] | None = None,
    ) -> str:
        """Envía mensaje interactivo con botones (y foto de encabezado opcional); devuelve el ID."""
        ...

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "es",
        body_params: list[str] | None = None,
    ) -> str:
        """Envía una plantilla aprobada (fuera de la ventana de 24 h)."""
        ...
