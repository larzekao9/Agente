import httpx

from nova.channel.delivery import is_retryable, is_status_event, parse_status
from nova.channel.models import ChannelSendError
from nova.channel.splitting import MAX_CAPTION, MAX_TEXT, split_payload, split_text


def test_splits_on_paragraphs_without_losing_text() -> None:
    paragraph = "producto " * 100
    text = "\n\n".join(paragraph.strip() for _ in range(9))
    parts = split_text(text)
    assert len(parts) > 1 and all(len(p) <= MAX_TEXT for p in parts)
    assert "\n\n".join(parts) == text


def test_splits_a_word_longer_than_the_limit() -> None:
    assert [len(p) for p in split_text("a" * 9000)] == [MAX_TEXT, MAX_TEXT, 9000 - 2 * MAX_TEXT]


def test_short_messages_are_left_alone() -> None:
    assert split_payload("text", {"text": "hola"}) == [("text", {"text": "hola"})]


def test_long_caption_goes_after_the_image() -> None:
    parts = split_payload("image", {"image_base64": "x", "caption": "qr " * MAX_CAPTION})
    assert parts[0] == ("image", {"image_base64": "x"})
    assert [mode for mode, _ in parts[1:]] == ["text"]


def test_only_retries_what_surely_did_not_arrive() -> None:
    assert is_retryable(ChannelSendError("x", status_code=500))
    assert is_retryable(ChannelSendError("x", status_code=429))
    assert not is_retryable(ChannelSendError("x", status_code=400))
    refused = ChannelSendError("x")
    refused.__cause__ = httpx.ConnectError("sin red")
    assert is_retryable(refused)
    timeout = ChannelSendError("x")
    timeout.__cause__ = httpx.ReadTimeout("pudo haber salido")
    # Pudo haber llegado: se repite un par de veces y no más.
    assert is_retryable(timeout, attempts=1)
    assert not is_retryable(timeout, attempts=2)


def test_reads_kapso_status_events() -> None:
    payload = {
        "message": {
            "id": "wamid.1",
            "kapso": {
                "direction": "outbound",
                "statuses": [{"errors": [{"code": 131026, "title": "no disponible"}]}],
            },
        }
    }
    assert parse_status("whatsapp.message.failed", payload) == (
        "wamid.1",
        "failed",
        "131026: no disponible",
    )
    assert is_status_event("", payload)
    assert not is_status_event("", {"message": {"kapso": {"direction": "inbound"}}})
