"""Capa 2/7: Detección y enmascarado de datos personales (PII) en respuestas y logs (§9)."""

import re

# Tarjetas de crédito/débito (13 a 19 dígitos con espacios o guiones)
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
# Correos electrónicos
_EMAIL_RE = re.compile(r"\b([a-zA-Z0-9._%+-])[a-zA-Z0-9._%+-]*@([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b")
# Teléfonos internacionales o locales (9 a 15 dígitos)
_PHONE_RE = re.compile(r"(?<!\d)(\+?\d[\d\s-]{7,13}\d)(?!\d)")
# Documentos de identidad etiquetados (DNI, RUC, CI, pasaporte, cédula)
_DOC_ID_RE = re.compile(
    r"\b(dni|ruc|cedula|cédula|pasaporte|ssn)\s*[:#-]?\s*([a-zA-Z0-9-]{6,15})\b",
    re.IGNORECASE,
)


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if len(digits) < 13 or len(digits) > 19:
        return match.group(0)
    return f"****-****-****-{digits[-4:]}"


def _mask_email(match: re.Match[str]) -> str:
    return f"{match.group(1)}***@{match.group(2)}"


def _mask_phone(match: re.Match[str]) -> str:
    raw = match.group(1)
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 9 or len(digits) > 15:
        return raw
    prefix = "+" if raw.startswith("+") else ""
    return f"{prefix}{'*' * (len(digits) - 3)}{digits[-3:]}"


def _mask_doc_id(match: re.Match[str]) -> str:
    label = match.group(1)
    val = match.group(2)
    visible = val[-3:] if len(val) >= 4 else "***"
    return f"{label}: {'*' * max(len(val) - 3, 3)}{visible}"


def detect_pii_types(text: str) -> list[str]:
    """Identifica qué tipos de datos personales sensibles aparecen en el texto."""
    found: list[str] = []
    if any(13 <= len(re.sub(r"\D", "", m.group(0))) <= 19 for m in _CARD_RE.finditer(text)):
        found.append("payment_card")
    if _EMAIL_RE.search(text):
        found.append("email")
    if _DOC_ID_RE.search(text):
        found.append("national_id")
    if any(9 <= len(re.sub(r"\D", "", m.group(1))) <= 15 for m in _PHONE_RE.finditer(text)):
        found.append("phone")
    return found


def mask_pii(text: str) -> str:
    """Enmascara tarjetas, correos, documentos de identidad y teléfonos para logs/respuestas."""
    masked = _CARD_RE.sub(_mask_card, text)
    masked = _EMAIL_RE.sub(_mask_email, masked)
    masked = _DOC_ID_RE.sub(_mask_doc_id, masked)
    masked = _PHONE_RE.sub(_mask_phone, masked)
    return masked
