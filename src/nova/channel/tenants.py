"""Un negocio por número de WhatsApp, cada uno con su propia clave del ARM.

`NOVA_WHATSAPP_NUMBERS` es un JSON:
`{"<phone_number_id>": {"tenant_id": "ferreteria", "arm_api_key": "..."}}`.
Vacío = instalación de un solo negocio (`NOVA_DEFAULT_TENANT_ID` + `ARM_API_KEY`).
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import structlog
from pydantic import BaseModel, SecretStr, ValidationError

from nova.config import Settings

logger = structlog.get_logger(__name__)


class WhatsAppNumber(BaseModel):
    tenant_id: str
    arm_api_key: SecretStr = SecretStr("")


@lru_cache(maxsize=8)
def _parse(raw: str) -> dict[str, WhatsAppNumber]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        return {str(k): WhatsAppNumber.model_validate(v) for k, v in data.items()}
    except (json.JSONDecodeError, AttributeError, ValidationError) as exc:
        # Nunca se registra el contenido: lleva claves.
        raise ValueError("NOVA_WHATSAPP_NUMBERS no es un JSON válido") from exc


def numbers(settings: Settings) -> dict[str, WhatsAppNumber]:
    return _parse(settings.nova_whatsapp_numbers.get_secret_value())


def phone_number_id_of(payload: dict[str, Any]) -> str:
    """Número de WhatsApp que recibió el mensaje, según el webhook."""
    for source in (payload, payload.get("conversation"), payload.get("data")):
        if isinstance(source, dict) and source.get("phone_number_id"):
            return str(source["phone_number_id"])
    return ""


def tenant_for_payload(settings: Settings, payload: dict[str, Any]) -> str | None:
    """Negocio dueño del número; `None` = número desconocido, no se atiende."""
    mapping = numbers(settings)
    if not mapping:
        return settings.nova_default_tenant_id
    number = phone_number_id_of(payload)
    if number in mapping:
        return mapping[number].tenant_id
    if number and number == settings.kapso_phone_number_id:
        return settings.nova_default_tenant_id
    logger.warning("webhook_unknown_phone_number", phone_number_id=number)
    return None


def arm_key_for_tenant(settings: Settings, tenant_id: str) -> str:
    """Clave del ARM del negocio. La global solo vale para el negocio por defecto."""
    if not settings.arm_enabled:
        return ""
    mapping = numbers(settings)
    for entry in mapping.values():
        if entry.tenant_id == tenant_id and entry.arm_api_key.get_secret_value().strip():
            return entry.arm_api_key.get_secret_value().strip()
    if tenant_id != settings.nova_default_tenant_id:
        return ""
    return settings.arm_api_key.get_secret_value().strip()


def settings_for_tenant(settings: Settings, tenant_id: str) -> Settings:
    """Ajustes para responder desde el número del negocio."""
    for number, entry in numbers(settings).items():
        if entry.tenant_id == tenant_id:
            return settings.model_copy(update={"kapso_phone_number_id": number})
    return settings
