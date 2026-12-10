"""Capa 5: Verificador de salida (§9: cifras desde BD, sin promesas ni competencia)."""

import re
import unicodedata
from decimal import Decimal

from pydantic import BaseModel, Field

# Frases prohibidas: promesas comerciales no autorizadas, confirmación de pago por bot, competencia
DEFAULT_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "competitor_recommendation",
        re.compile(
            r"\b(recomiendo|te sugiero|mejor usa|prueba con)\s+"
            r"(olva|shalom|dhl|fedex|ups|rappi|pedidosya|mercado\s*libre|amazon|temu)\b"
        ),
    ),
    (
        "unauthorized_payment_confirmation",
        re.compile(
            r"\b(tu pago ha sido confirmado|pago confirmado exitosamente|"
            r"he confirmado tu pago|acabo de aprobar tu pago)\b"
        ),
    ),
    (
        "unauthorized_discount_promise",
        re.compile(
            r"\b(te doy un descuento|te hago un descuento|aplico un descuento del|"
            r"te regalo el envio|te dejo el precio en)\b"
        ),
    ),
)

_MONEY_OR_NUMBER_RE = re.compile(
    r"(?:usd|us\$|\$|s/|s\.)\s*(\d+(?:[.,]\d{1,2})?)|(\d+(?:[.,]\d{1,2})?)\s*(?:usd|dolares|soles)"
)


class OutputVerificationResult(BaseModel):
    """Resultado de verificar una respuesta antes de enviarla a la bandeja de salida."""

    ok: bool
    violations: list[str] = Field(default_factory=list)
    unauthorized_amounts: list[str] = Field(default_factory=list)


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_accents).strip()


def cents_to_amount_str(cents: int) -> str:
    """Formatea centavos a cadena decimal exacta (ej. 3500 -> '35.00')."""
    return f"{Decimal(cents) / Decimal(100):.2f}"


def normalize_amount_str(raw: str) -> str:
    """Normaliza una cifra monetaria a 2 decimales para comparación exacta."""
    cleaned = raw.replace(",", ".").strip()
    return f"{Decimal(cleaned):.2f}"


def extract_monetary_amounts(text: str) -> list[str]:
    """Extrae montos monetarios mencionados en un texto normalizados a 2 decimales."""
    norm = _normalize(text)
    amounts: list[str] = []
    for match in _MONEY_OR_NUMBER_RE.finditer(norm):
        raw = match.group(1) or match.group(2)
        if raw:
            amounts.append(normalize_amount_str(raw))
    return amounts


def verify_output_text(
    reply_text: str,
    *,
    authorized_cents: set[int] | None = None,
    allow_payment_confirmation_phrase: bool = False,
) -> OutputVerificationResult:
    """Verifica que la respuesta no invente cifras monetarias ni contenga frases prohibidas."""
    violations: list[str] = []
    unauthorized_amounts: list[str] = []

    norm = _normalize(reply_text)
    for label, pattern in DEFAULT_FORBIDDEN_PATTERNS:
        if label == "unauthorized_payment_confirmation" and allow_payment_confirmation_phrase:
            continue
        if pattern.search(norm):
            violations.append(label)

    # Verificar montos monetarios contra cifras autorizadas por herramientas/BD
    if authorized_cents is not None:
        allowed_strs = {cents_to_amount_str(c) for c in authorized_cents}
        mentioned = extract_monetary_amounts(reply_text)
        for amt in mentioned:
            if amt not in allowed_strs:
                unauthorized_amounts.append(amt)
        if unauthorized_amounts:
            violations.append("ungrounded_monetary_amount")

    return OutputVerificationResult(
        ok=len(violations) == 0,
        violations=violations,
        unauthorized_amounts=unauthorized_amounts,
    )
