"""Capa 1: Parser de payloads de webhook de Kapso a mensajes internos normalizados.

Soporta:
- Mensajes individuales y lotes agrupados por Kapso (con sequence_number).
- Identidad con business_scoped_user_id y/o teléfono (H8).
- Tipos: text, interactive (button_reply y list_reply), image (kapso.media_url / media_data),
  audio (con transcripción automática de Kapso si existe), document, sticker,
  reaction, location, contacts y citas (context.id).
"""

from datetime import UTC, datetime
from typing import Any

from nova.channel.models import Attachment, CustomerIdentity, MessageKind, NormalizedMessage

_VALID_MESSAGE_TYPES: frozenset[str] = frozenset(
    {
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
    }
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_timestamp(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, datetime):
        return raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=UTC)
    if isinstance(raw_ts, (int, float)):
        return datetime.fromtimestamp(float(raw_ts), tz=UTC)
    if isinstance(raw_ts, str):
        raw_str = raw_ts.strip()
        if raw_str.isdigit():
            return datetime.fromtimestamp(float(raw_str), tz=UTC)
        try:
            parsed = datetime.fromisoformat(raw_str.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _extract_identity(payload: dict[str, Any], msg: dict[str, Any]) -> CustomerIdentity:
    contact = _as_dict(payload.get("contact"))
    conversation = _as_dict(payload.get("conversation"))
    profile = _as_dict(contact.get("profile"))

    bsuid = (
        msg.get("business_scoped_user_id")
        or contact.get("business_scoped_user_id")
        or conversation.get("business_scoped_user_id")
    )
    phone = (
        msg.get("from")
        or contact.get("phone_number")
        or contact.get("wa_id")
        or conversation.get("phone_number")
    )
    display_name = contact.get("name") or profile.get("name") or conversation.get("contact_name")

    return CustomerIdentity(
        business_scoped_user_id=str(bsuid) if bsuid else None,
        phone_number=str(phone) if phone else None,
        display_name=str(display_name) if display_name else None,
    )


def _parse_single_message(
    *,
    payload: dict[str, Any],
    msg: dict[str, Any],
    tenant_id: str,
    idempotency_key: str,
    batch_index: int | None = None,
) -> NormalizedMessage:
    conversation = _as_dict(payload.get("conversation"))
    identity = _extract_identity(payload, msg)

    ext_msg_id = str(msg.get("id") or msg.get("wamid") or f"{idempotency_key}:{batch_index or 0}")
    conv_id = str(conversation.get("id") or msg.get("conversation_id") or identity.canonical_key)

    raw_type = str(msg.get("type") or "unknown").lower()
    message_type: MessageKind = (
        raw_type if raw_type in _VALID_MESSAGE_TYPES else "unknown"  # type: ignore[assignment]
    )

    # Cita / respuesta a un mensaje específico (context.id)
    context_obj = _as_dict(msg.get("context"))
    reply_to_id = str(context_obj["id"]) if context_obj.get("id") else None

    text: str | None = None
    button_reply_id: str | None = None
    reaction_emoji: str | None = None
    reaction_target_id: str | None = None
    location_data: dict[str, Any] | None = None
    contacts_data: list[dict[str, Any]] | None = None
    attachments: list[Attachment] = []

    kapso_meta = _as_dict(msg.get("kapso"))
    media_data = _as_dict(kapso_meta.get("media_data")) or _as_dict(msg.get("media_data"))
    media_url = kapso_meta.get("media_url") or media_data.get("url")

    if message_type == "text":
        text_obj = msg.get("text")
        if isinstance(text_obj, dict):
            text = str(text_obj.get("body") or "").strip() or None
        elif isinstance(text_obj, str):
            text = text_obj.strip() or None

    elif message_type == "interactive":
        interactive = _as_dict(msg.get("interactive"))
        reply = _as_dict(interactive.get("button_reply")) or _as_dict(interactive.get("list_reply"))
        if reply:
            button_reply_id = str(reply.get("id")) if reply.get("id") else None
            title = reply.get("title")
            text = str(title).strip() if title else None

    elif message_type == "image":
        image_obj = _as_dict(msg.get("image"))
        caption = image_obj.get("caption")
        if caption:
            text = str(caption).strip() or None
        byte_size = media_data.get("byte_size")
        filename = media_data.get("filename")
        attachments.append(
            Attachment(
                kind="image",
                url=str(media_url) if media_url else None,
                mime_type=str(
                    media_data.get("content_type")
                    or media_data.get("mime_type")
                    or image_obj.get("mime_type")
                    or "image/jpeg"
                ),
                size_bytes=byte_size if isinstance(byte_size, int) else None,
                filename=str(filename) if filename else None,
            )
        )

    elif message_type == "audio":
        audio_obj = _as_dict(msg.get("audio"))
        transcript_obj = kapso_meta.get("transcript") or kapso_meta.get("transcription")
        transcription: str | None = None
        if isinstance(transcript_obj, dict):
            raw_t = transcript_obj.get("text")
            transcription = str(raw_t).strip() if raw_t else None
        elif isinstance(transcript_obj, str):
            transcription = transcript_obj.strip() or None
        if transcription:
            text = transcription
        attachments.append(
            Attachment(
                kind="audio",
                url=str(media_url) if media_url else None,
                mime_type=str(
                    media_data.get("content_type") or audio_obj.get("mime_type") or "audio/ogg"
                ),
                transcription=transcription,
            )
        )

    elif message_type == "document":
        doc_obj = _as_dict(msg.get("document"))
        caption = doc_obj.get("caption")
        if caption:
            text = str(caption).strip() or None
        attachments.append(
            Attachment(
                kind="document",
                url=str(media_url) if media_url else None,
                mime_type=str(
                    media_data.get("content_type") or doc_obj.get("mime_type") or "application/pdf"
                ),
                filename=str(media_data.get("filename") or doc_obj.get("filename") or "document"),
            )
        )

    elif message_type == "video":
        # El video no se descarga ni se mira: se contesta con un aviso.
        caption = _as_dict(msg.get("video")).get("caption")
        if caption:
            text = str(caption).strip() or None

    elif message_type == "sticker":
        attachments.append(
            Attachment(
                kind="sticker",
                url=str(media_url) if media_url else None,
                mime_type="image/webp",
            )
        )

    elif message_type == "reaction":
        reaction_obj = _as_dict(msg.get("reaction"))
        emoji = reaction_obj.get("emoji")
        target_id = reaction_obj.get("message_id")
        reaction_emoji = str(emoji) if emoji is not None else ""
        text = reaction_emoji or None
        reaction_target_id = str(target_id) if target_id else None

    elif message_type == "location":
        loc_obj = _as_dict(msg.get("location"))
        location_data = {
            "latitude": loc_obj.get("latitude"),
            "longitude": loc_obj.get("longitude"),
            "name": loc_obj.get("name"),
            "address": loc_obj.get("address"),
        }
        loc_label = loc_obj.get("name") or loc_obj.get("address") or ""
        lat = loc_obj.get("latitude")
        lng = loc_obj.get("longitude")
        coords = f"({lat}, {lng})" if lat is not None and lng is not None else ""
        text = f"[Ubicación] {loc_label} {coords}".strip()

    elif message_type == "contacts":
        raw_contacts = msg.get("contacts")
        if isinstance(raw_contacts, list):
            contacts_data = [c for c in raw_contacts if isinstance(c, dict)]
            names = [
                str(_as_dict(c.get("name")).get("formatted_name") or c.get("name") or "Contacto")
                for c in contacts_data
            ]
            text = f"[Contacto compartido: {', '.join(names)}]" if names else "[Contacto]"

    seq_raw = msg.get("sequence_number")
    sequence_number = int(seq_raw) if isinstance(seq_raw, int) else batch_index

    received_at = _parse_timestamp(msg.get("timestamp") or payload.get("timestamp"))
    effective_idem = idempotency_key if batch_index is None else f"{idempotency_key}:{batch_index}"

    return NormalizedMessage(
        tenant_id=tenant_id,
        channel="whatsapp",
        external_message_id=ext_msg_id,
        conversation_id=conv_id,
        idempotency_key=effective_idem,
        message_type=message_type,
        identity=identity,
        text=text,
        button_reply_id=button_reply_id,
        reply_to_message_id=reply_to_id,
        reaction_emoji=reaction_emoji,
        reaction_target_id=reaction_target_id,
        location_data=location_data,
        contacts_data=contacts_data,
        attachments=attachments,
        received_at=received_at,
        sequence_number=sequence_number,
    )


def parse_kapso_webhook(
    payload: dict[str, Any],
    *,
    tenant_id: str,
    idempotency_key: str,
) -> list[NormalizedMessage]:
    """Convierte un payload de webhook de Kapso en lista ordenada de NormalizedMessage."""
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, list):
        messages_raw = [m for m in raw_messages if isinstance(m, dict)]
        parsed = [
            _parse_single_message(
                payload=payload,
                msg=m,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                batch_index=idx,
            )
            for idx, m in enumerate(messages_raw)
        ]
        return sorted(
            parsed,
            key=lambda m: (
                m.received_at,
                m.sequence_number if m.sequence_number is not None else 0,
            ),
        )

    msg_obj = payload.get("message")
    if not isinstance(msg_obj, dict):
        data_dict = _as_dict(payload.get("data"))
        msg_obj = data_dict.get("message")

    if isinstance(msg_obj, dict):
        return [
            _parse_single_message(
                payload=payload,
                msg=msg_obj,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
            )
        ]

    return []
