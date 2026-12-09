"""Pruebas unitarias base (CI-safe, sin dependencias externas)."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from nova.channel.models import CustomerIdentity, NormalizedMessage
from nova.main import app


def test_health_endpoint() -> None:
    """El endpoint /health responde 200 con estado ok."""
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == "0.1.0"


def test_customer_identity_canonical_key() -> None:
    """Soporta identidad por business_scoped_user_id (sin teléfono) o por teléfono (H8)."""
    bsuid_only = CustomerIdentity(business_scoped_user_id="bsuid_123")
    assert bsuid_only.canonical_key == "bsuid:bsuid_123"

    phone_only = CustomerIdentity(phone_number="+51999888777")
    assert phone_only.canonical_key == "phone:+51999888777"

    with pytest.raises(ValueError):
        _ = CustomerIdentity().canonical_key


def test_normalized_message_schema() -> None:
    """El contrato de mensaje normalizado incluye tenant_id y versión de esquema (§10b)."""
    msg = NormalizedMessage(
        tenant_id="default",
        external_message_id="wamid.123",
        conversation_id="conv_1",
        idempotency_key="idem_1",
        identity=CustomerIdentity(business_scoped_user_id="u_1"),
        text="Hola, quiero cotizar",
        received_at=datetime.now(UTC),
    )
    assert msg.schema_version == 1
    assert msg.tenant_id == "default"
    assert msg.channel == "whatsapp"
