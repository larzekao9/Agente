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


def compute_arm_inbox_signature(
    method: str,
    path_with_query: str,
    raw_body: bytes,
    timestamp: str,
    secret: str,
    tenant_id: str,
) -> str:
    """Firma D8: HMAC-SHA256 sobre `"<timestamp>.<MÉTODO> <ruta>\\n<tenant>\\n<cuerpo>"`.

    El negocio va firmado: una petición capturada no se puede repetir cambiando `X-Tenant-Id`.
    """
    prefix = f"{timestamp}.{method.upper()} {path_with_query}\n{tenant_id}\n".encode()
    mac = hmac.new(secret.encode("utf-8"), prefix + raw_body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def verify_arm_inbox_signature(
    method: str,
    path_with_query: str,
    raw_body: bytes,
    *,
    tenant_id: str,
    signature: str | None,
    timestamp: str | None,
    secret: str,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verifica llamadas firmadas ARM → agente (D8) con ventana de 5 minutos."""
    if not secret or not signature or not timestamp or not tenant_id:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > tolerance_seconds:
        return False
    expected = compute_arm_inbox_signature(
        method, path_with_query, raw_body, timestamp, secret, tenant_id
    )
    return hmac.compare_digest(expected, signature.strip().lower())
