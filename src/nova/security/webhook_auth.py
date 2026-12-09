"""Capa 2: Verificación de firma HMAC-SHA256 para webhooks de Kapso.

Hecho verificado de Kapso (§3):
- Header: X-Webhook-Signature
- Algoritmo: HMAC-SHA256 hexadecimal sobre el cuerpo crudo (bytes), SIN prefijo 'sha256='.
- Comparación obligatoria en tiempo constante (hmac.compare_digest).
"""

import hashlib
import hmac


def compute_kapso_signature(raw_body: bytes, secret: str) -> str:
    """Calcula la firma HMAC-SHA256 hexadecimal esperada para un cuerpo crudo."""
    return hmac.new(
        key=secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()


def verify_kapso_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Verifica X-Webhook-Signature en tiempo constante.

    Devuelve False si falta el secreto, falta la cabecera o la firma no coincide.
    """
    if not secret or not signature_header:
        return False

    provided = signature_header.strip().lower()
    # Kapso NO usa prefijo 'sha256='; rechazar explícitamente si viene mal formado.
    if len(provided) != 64:
        return False

    expected = compute_kapso_signature(raw_body, secret)
    return hmac.compare_digest(expected, provided)
