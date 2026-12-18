"""Cada número de WhatsApp atiende un negocio con su propia clave del ARM."""

import json

from pydantic import SecretStr

from nova.channel import tenants
from nova.config import get_settings


def _settings(mapping: dict[str, dict[str, str]] | None) -> object:
    return get_settings().model_copy(
        update={
            "nova_default_tenant_id": "ferreteria",
            "arm_api_key": SecretStr("clave-global"),
            "kapso_phone_number_id": "100",
            "nova_whatsapp_numbers": SecretStr(json.dumps(mapping) if mapping else ""),
        }
    )


def test_single_business_keeps_previous_behaviour() -> None:
    cfg = _settings(None)
    assert tenants.tenant_for_payload(cfg, {}) == "ferreteria"  # type: ignore[arg-type]
    assert tenants.arm_key_for_tenant(cfg, "ferreteria") == "clave-global"  # type: ignore[arg-type]


def test_each_number_uses_its_business_and_key() -> None:
    cfg = _settings({"200": {"tenant_id": "libreria", "arm_api_key": "clave-libreria"}})
    payload = {"conversation": {"phone_number_id": "200"}}
    assert tenants.tenant_for_payload(cfg, payload) == "libreria"  # type: ignore[arg-type]
    assert tenants.arm_key_for_tenant(cfg, "libreria") == "clave-libreria"  # type: ignore[arg-type]
    assert tenants.settings_for_tenant(cfg, "libreria").kapso_phone_number_id == "200"  # type: ignore[arg-type]


def test_unknown_number_is_not_served_and_never_borrows_the_global_key() -> None:
    cfg = _settings({"200": {"tenant_id": "libreria"}})
    assert tenants.tenant_for_payload(cfg, {"phone_number_id": "999"}) is None  # type: ignore[arg-type]
    assert tenants.arm_key_for_tenant(cfg, "libreria") == ""  # type: ignore[arg-type]


def test_default_key_does_not_authorize_other_tenants_without_mapping() -> None:
    assert tenants.arm_key_for_tenant(_settings(None), "other") == ""  # type: ignore[arg-type]
