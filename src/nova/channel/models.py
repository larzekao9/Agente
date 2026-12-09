"""Contratos normalizados de canal (§10b: el núcleo no depende de Kapso)."""

from datetime import datetime
from typing import Literal, Protocol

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


class NormalizedMessage(BaseModel):
    """Mensaje interno normalizado independiente del canal (Kapso, web, etc.)."""

    schema_version: int = 1
    tenant_id: str
    channel: Literal["whatsapp", "web", "instagram", "email"] = "whatsapp"
    external_message_id: str
    conversation_id: str
    idempotency_key: str
    identity: CustomerIdentity
    text: str | None = None
    button_reply_id: str | None = None
    attachments: list[Attachment] = Field(default_factory=list)
    received_at: datetime
    sequence_number: int | None = None


class ChannelAdapter(Protocol):
    """Contrato que todo adaptador de canal debe implementar."""

    async def send_text(self, conversation_id: str, text: str) -> str:
        """Envía texto libre y devuelve el ID externo del mensaje."""
        ...
