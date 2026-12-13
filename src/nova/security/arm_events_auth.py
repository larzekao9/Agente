"""Verificación de eventos firmados del ARM (HMAC-SHA256 sobre `"<timestamp>.<bytes crudos>"`)."""

import hashlib
import hmac
import time


def compute_arm_event_signature(raw_body: bytes, timestamp: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + raw_body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def verify_arm_event_signature(
    raw_body: bytes,
    *,
    signature: str | None,
    timestamp: str | None,
    secret: str,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Falso si falta algo, el timestamp sale de la ventana o la firma no coincide."""
    if not secret or not signature or not timestamp:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > tolerance_seconds:
        return False
    expected = compute_arm_event_signature(raw_body, timestamp, secret)
    return hmac.compare_digest(expected, signature.strip().lower())
