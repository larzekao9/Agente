"""Un negocio por número de WhatsApp, cada uno con su propia clave del ARM.

Orden de resolución: registro en memoria (base de datos) → `NOVA_WHATSAPP_NUMBERS` →
`KAPSO_PHONE_NUMBER_ID` → negocio por defecto (solo si no hay canales registrados).
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import structlog
from pydantic import BaseModel, SecretStr, ValidationError

from nova.channel.negocios import calcular_clave_arm, registro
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
    reg = registro()
    mapping = numbers(settings)
    number = phone_number_id_of(payload)
    if number and number in reg.canales:
        return reg.canales[number]
    if number and number in mapping:
        return mapping[number].tenant_id
    if number and number == settings.kapso_phone_number_id:
        return settings.nova_default_tenant_id
    # Solo cae en el negocio por defecto si no existe ningún canal registrado ni mapa en entorno.
    if not reg.hay_canales and not mapping:
        return settings.nova_default_tenant_id
    logger.warning("webhook_unknown_phone_number", phone_number_id=number)
    return None


def arm_key_for_tenant(
    settings: Settings,
    tenant_id: str,
    *,
    permitir_global_sin_registro: bool = True,
) -> str:
    """Clave del ARM del negocio: entorno → calculada de ajustes → global (solo default)."""
    mapping = numbers(settings)
    for entry in mapping.values():
        if entry.tenant_id == tenant_id and entry.arm_api_key.get_secret_value().strip():
            return entry.arm_api_key.get_secret_value().strip()
    reg = registro()
    ajustes, _canal = reg.por_tenant.get(tenant_id, (None, None))
    secreto = settings.arm_events_secret.get_secret_value().strip()
    if ajustes is not None and secreto:
        return calcular_clave_arm(secreto, tenant_id, ajustes.credencial_version)
    if tenant_id == settings.nova_default_tenant_id:
        return settings.arm_api_key.get_secret_value().strip()
    if permitir_global_sin_registro and not mapping and not reg.hay_canales and not reg.hay_ajustes:
        return settings.arm_api_key.get_secret_value().strip()
    return ""


def settings_for_tenant(settings: Settings, tenant_id: str) -> Settings:
    """Ajustes del negocio: número de Kapso, trato, nombre e indicaciones del agente."""
    updates: dict[str, Any] = {}
    mapping = numbers(settings)
    for number, entry in mapping.items():
        if entry.tenant_id == tenant_id:
            updates["kapso_phone_number_id"] = number
            break
    reg = registro()
    ajustes, canal = reg.por_tenant.get(tenant_id, (None, None))
    if canal is not None and canal.external_id and canal.estado == "conectado":
        updates.setdefault("kapso_phone_number_id", canal.external_id)
    if "kapso_phone_number_id" not in updates:
        usa_global = tenant_id == settings.nova_default_tenant_id or (
            not reg.hay_canales and not mapping
        )
        if not usa_global:
            updates["kapso_phone_number_id"] = ""
    if ajustes is not None:
        updates["agent_trato"] = ajustes.agente.trato
        updates["agente_nombre"] = ajustes.agente.nombre
        updates["agente_indicaciones"] = ajustes.agente.indicaciones
    if not updates:
        return settings
    return settings.model_copy(update=updates)
