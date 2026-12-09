"""Pruebas unitarias de Fase 1: firma HMAC, ventana 24 h, parser Kapso, storage y adaptador."""

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.channel.models import ChannelSendError, InteractiveButton
from nova.config import Settings
from nova.infra.storage import (
    MAX_MEDIA_SIZE_BYTES,
    LocalPrivateStorage,
    MediaValidationError,
)
from nova.security.webhook_auth import compute_kapso_signature, verify_kapso_signature
from nova.security.window_policy import decide_delivery_mode, is_window_closed_error


def test_kapso_signature_verification() -> None:
    secret = "test_webhook_secret_123"
    raw = b'{"message":{"id":"wamid.1","type":"text","text":{"body":"hola"}}}'
    valid_sig = compute_kapso_signature(raw, secret)

    assert verify_kapso_signature(raw, valid_sig, secret) is True
    assert verify_kapso_signature(raw + b" ", valid_sig, secret) is False
    assert verify_kapso_signature(raw, f"sha256={valid_sig}", secret) is False
    assert verify_kapso_signature(raw, None, secret) is False
    assert verify_kapso_signature(raw, valid_sig, "") is False


def test_24h_window_policy_and_131047() -> None:
    now = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)

    # Ventana abierta (2 horas desde el último entrante)
    assert decide_delivery_mode(now - timedelta(hours=2), now=now).use_template is False

    # Dentro del margen de seguridad (23 h 56 min) -> plantilla
    assert decide_delivery_mode(now - timedelta(hours=23, minutes=56), now=now).use_template is True

    # Ventana vencida (25 horas) -> plantilla
    assert decide_delivery_mode(now - timedelta(hours=25), now=now).use_template is True

    # Sin historial entrante -> plantilla
    assert decide_delivery_mode(None, now=now).use_template is True

    # Detección de error 131047
    assert is_window_closed_error("131047") is True
    assert is_window_closed_error(131047) is True
    assert is_window_closed_error(None, "Re-engagement message (#131047)") is True
    assert is_window_closed_error("500", "Internal error") is False


def test_parse_kapso_bsuid_only_and_interactive_and_media() -> None:
    # 1. Mensaje solo con business_scoped_user_id (sin teléfono, H8)
    bsuid_payload = {
        "conversation": {"id": "conv_bsuid_1"},
        "contact": {"business_scoped_user_id": "bsuid_abc", "name": "Ana"},
        "message": {
            "id": "wamid.bsuid",
            "type": "interactive",
            "timestamp": "1765292400",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": "btn_human", "title": "Hablar con persona"},
            },
        },
    }
    msgs = parse_kapso_webhook(bsuid_payload, tenant_id="default", idempotency_key="idem_1")
    assert len(msgs) == 1
    assert msgs[0].identity.phone_number is None
    assert msgs[0].identity.business_scoped_user_id == "bsuid_abc"
    assert msgs[0].identity.canonical_key == "bsuid:bsuid_abc"
    assert msgs[0].button_reply_id == "btn_human"
    assert msgs[0].text == "Hablar con persona"

    # 2. Imagen con kapso.media_url y audio con transcripción en un lote desordenado
    batch_payload = {
        "conversation": {"id": "conv_batch_1"},
        "contact": {"phone_number": "+51999111222"},
        "messages": [
            {
                "id": "wamid.2",
                "type": "audio",
                "timestamp": "1765292405",
                "sequence_number": 2,
                "kapso": {
                    "media_url": "https://cdn.kapso.ai/audio.ogg",
                    "transcript": {"text": "Quiero pagar por Yape", "language": "es"},
                },
            },
            {
                "id": "wamid.1",
                "type": "image",
                "timestamp": "1765292401",
                "sequence_number": 1,
                "image": {"caption": "Mi comprobante"},
                "kapso": {
                    "media_url": "https://cdn.kapso.ai/receipt.jpg",
                    "media_data": {
                        "content_type": "image/jpeg",
                        "byte_size": 12345,
                        "filename": "voucher.jpg",
                    },
                },
            },
        ],
    }
    batch_msgs = parse_kapso_webhook(batch_payload, tenant_id="default", idempotency_key="idem_b")
    assert [m.external_message_id for m in batch_msgs] == ["wamid.1", "wamid.2"]
    assert batch_msgs[0].attachments[0].kind == "image"
    assert batch_msgs[0].attachments[0].url == "https://cdn.kapso.ai/receipt.jpg"
    assert batch_msgs[1].text == "Quiero pagar por Yape"
    assert batch_msgs[1].attachments[0].transcription == "Quiero pagar por Yape"


def test_local_private_storage_validation_and_permissions(tmp_path: Path) -> None:
    storage = LocalPrivateStorage(tmp_path / "receipts")

    stored = storage.save_bytes(
        tenant_id="default",
        content=b"\xff\xd8\xff\xe0fake-jpeg-bytes",
        mime_type="image/jpeg",
        original_filename="../comprobante.jpg",
    )
    assert stored.storage_backend == "local"
    assert stored.size_bytes == 19
    assert storage.read_bytes(stored.storage_key) == b"\xff\xd8\xff\xe0fake-jpeg-bytes"

    saved_file = (tmp_path / "receipts" / stored.storage_key).resolve()
    mode = stat.S_IMODE(saved_file.stat().st_mode)
    assert mode == 0o600

    with pytest.raises(MediaValidationError):
        storage.save_bytes(tenant_id="default", content=b"<html>", mime_type="text/html")

    with pytest.raises(MediaValidationError):
        storage.save_bytes(tenant_id="default", content=b"", mime_type="image/png")

    with pytest.raises(MediaValidationError):
        storage.save_bytes(
            tenant_id="default",
            content=b"a" * (MAX_MEDIA_SIZE_BYTES + 1),
            mime_type="image/png",
        )


async def test_kapso_adapter_send_and_131047_parsing() -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        if body.get("type") == "text" and body["text"]["body"] == "TRIGGER_131047":
            return httpx.Response(
                400,
                json={"error": {"code": 131047, "message": "Re-engagement message required"}},
            )
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.1"}]})

    transport = httpx.MockTransport(handler)
    settings = Settings(
        kapso_api_key=SecretStr("test_key"),
        kapso_phone_number_id="123456789",
    )
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = KapsoAdapter(settings, client=client)

        msg_id = await adapter.send_text("+51999111222", "Hola")
        assert msg_id == "wamid.out.1"

        btn_id = await adapter.send_buttons(
            "+51999111222",
            "¿Cómo prefieres continuar?",
            [
                InteractiveButton(id="opt_a", title="Pagar aquí"),
                InteractiveButton(id="opt_human", title="Hablar con persona"),
            ],
        )
        assert btn_id == "wamid.out.1"
        assert captured[-1]["type"] == "interactive"

        tpl_id = await adapter.send_template(
            "+51999111222",
            "pago_confirmado",
            body_params=["PED-001"],
        )
        assert tpl_id == "wamid.out.1"
        assert captured[-1]["type"] == "template"

        with pytest.raises(ChannelSendError) as exc_info:
            await adapter.send_text("+51999111222", "TRIGGER_131047")
        assert exc_info.value.error_code == "131047"
