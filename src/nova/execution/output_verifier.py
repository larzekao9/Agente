"""Capa 5: Verificador de salida (§9: cifras y códigos del ARM, sin promesas ni competencia)."""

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

# Cifra con o sin separador de miles: «75», «75.50», «1.450», «1.450,00», «1,450.00».
AMOUNT = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_NUMBER_RE = re.compile(rf"(?<![\w.])({AMOUNT})(?![\w])")

# La moneda tiene que ser una palabra suelta: «aguarrás. 3. Rodillo» no es «S. 3» (soles).
_MONEY_OR_NUMBER_RE = re.compile(
    rf"(?<![a-z0-9])(?:usd|us\$|rd\$|r\$|c\$|\$u|\$|s/|s\.|bs\.?|₲|₡|€)\s*({AMOUNT})"
    rf"|({AMOUNT})\s*(?:usd|dolares|soles|bs\.?|bolivianos|pesos|cop|clp|ars|mxn|"
    rf"guaranies|reales|quetzales|lempiras|cordobas|colones|euros)"
)

_ORDER_CODE_RE = re.compile(r"\b(p-\d{3,})\b", re.IGNORECASE)
_TIME_COLON_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_TIME_AMPM_RE = re.compile(r"\b(1[0-2]|0?[1-9])\s*(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b")
_TIME_HRS_RE = re.compile(r"\b([01]?\d|2[0-3])\s*(?:hrs?\.?|horas?)\b")
_DEADLINE_RE = re.compile(r"\b(\d+)\s*(dias?|horas?|semanas?|mes(?:es)?|anos?|minutos?|min)\b")
_URL_RE = re.compile(r"(?:https?://[^\s<>\"')]+|www\.[^\s<>\"')]+)", re.IGNORECASE)
_LONG_DIGITS_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s\-]{6,18}\d)(?!\d)")


class OutputVerificationResult(BaseModel):
    """Resultado de verificar una respuesta antes de enviarla a la bandeja de salida."""

    ok: bool
    violations: list[str] = Field(default_factory=list)
    unauthorized_amounts: list[str] = Field(default_factory=list)
    unauthorized_order_codes: list[str] = Field(default_factory=list)
    unauthorized_times: list[str] = Field(default_factory=list)
    unauthorized_deadlines: list[str] = Field(default_factory=list)
    unauthorized_phones_or_accounts: list[str] = Field(default_factory=list)
    unauthorized_urls: list[str] = Field(default_factory=list)
    missing_required: list[str] = Field(default_factory=list)


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_accents).strip()


def cents_to_amount_str(cents: int) -> str:
    """Formatea centavos a cadena decimal exacta (ej. 3500 -> '35.00')."""
    return f"{Decimal(cents) / Decimal(100):.2f}"


def bs_to_amount_str(amount_bs: float | Decimal) -> str:
    """Formatea un monto en bolivianos del ARM a 2 decimales (ej. 170 -> '170.00')."""
    return f"{Decimal(str(amount_bs)):.2f}"


def normalize_amount_str(raw: str) -> str:
    """Normaliza una cifra monetaria a 2 decimales para comparación exacta."""
    cleaned = raw.strip()
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", cleaned):  # solo miles: «1.450»
        cleaned = re.sub(r"[.,]", "", cleaned)
    elif re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+[.,]\d{1,2}", cleaned):  # «1.450,00»
        cleaned = re.sub(r"[.,](?=.*[.,])", "", cleaned)
    return f"{Decimal(cleaned.replace(',', '.')):.2f}"


def numbers_in(text: str) -> set[float]:
    """Toda cifra escrita en la conversación, para poder repetirla («tus 500 Bs»)."""
    return {float(normalize_amount_str(n)) for n in _NUMBER_RE.findall(_normalize(text))}


def extract_monetary_amounts(text: str) -> list[str]:
    """Extrae montos monetarios mencionados en un texto normalizados a 2 decimales."""
    norm = _normalize(text)
    amounts: list[str] = []
    for match in _MONEY_OR_NUMBER_RE.finditer(norm):
        raw = match.group(1) or match.group(2)
        if raw:
            amounts.append(normalize_amount_str(raw))
    return amounts


def extract_order_codes(text: str) -> list[str]:
    """Extrae códigos de pedido tipo `P-0001` en mayúsculas."""
    return [m.group(1).upper() for m in _ORDER_CODE_RE.finditer(text)]


def extract_times(text: str) -> list[str]:
    """Extrae menciones de horas normalizadas (ej. '08:00', '18:30')."""
    norm = _normalize(text)
    found: list[str] = []
    for m in _TIME_COLON_RE.finditer(norm):
        h, mn = int(m.group(1)), int(m.group(2))
        found.append(f"{h:02d}:{mn:02d}")
    for m in _TIME_AMPM_RE.finditer(norm):
        h = int(m.group(1))
        mn = int(m.group(2) or "0")
        ampm = m.group(3).replace(".", "")
        if ampm == "pm" and h < 12:
            h += 12
        elif ampm == "am" and h == 12:
            h = 0
        found.append(f"{h:02d}:{mn:02d}")
    for m in _TIME_HRS_RE.finditer(norm):
        h = int(m.group(1))
        # Evitar confundir plazos como "24 horas" con una hora del día si ya lo captura plazo
        if 0 <= h <= 23:
            found.append(f"{h:02d}:00")
    return found


def extract_deadlines(text: str) -> list[str]:
    """Extrae plazos como '7 dias', '24 horas', '2 semanas' normalizados."""
    norm = _normalize(text)
    out: list[str] = []
    for m in _DEADLINE_RE.finditer(norm):
        qty = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("dia"):
            unit_norm = "dia"
        elif unit.startswith("hora"):
            unit_norm = "hora"
        elif unit.startswith("semana"):
            unit_norm = "semana"
        elif unit.startswith("mes"):
            unit_norm = "mes"
        elif unit.startswith("ano"):
            unit_norm = "ano"
        else:
            unit_norm = "minuto"
        out.append(f"{qty} {unit_norm}")
    return out


def extract_urls(text: str) -> list[str]:
    """Extrae enlaces URL sin signos de puntuación finales."""
    return [m.group(0).rstrip(".,;:!?") for m in _URL_RE.finditer(text)]


def extract_phones_and_accounts(text: str) -> list[str]:
    """Extrae secuencias numéricas largas (teléfonos o cuentas de 7+ dígitos)."""
    # Quitar URLs primero para no extraer coordenadas/IDs dentro de enlaces
    cleaned = _URL_RE.sub(" ", text)
    results: list[str] = []
    for m in _LONG_DIGITS_RE.finditer(cleaned):
        digits = re.sub(r"\D", "", m.group(0))
        if len(digits) >= 7:
            results.append(digits)
    return results


def verify_output_text(
    reply_text: str,
    *,
    authorized_cents: set[int] | None = None,
    authorized_amounts_bs: set[float] | None = None,
    authorized_order_codes: set[str] | None = None,
    authorized_facts_text: str | None = None,
    required_tokens: set[str] | None = None,
    allow_payment_confirmation_phrase: bool = False,
) -> OutputVerificationResult:
    """Verifica que la respuesta no invente datos del ARM ni contenga frases prohibidas."""
    violations: list[str] = []
    unauthorized_amounts: list[str] = []
    unauthorized_order_codes: list[str] = []
    unauthorized_times: list[str] = []
    unauthorized_deadlines: list[str] = []
    unauthorized_phones_or_accounts: list[str] = []
    unauthorized_urls: list[str] = []
    missing_required: list[str] = []

    norm = _normalize(reply_text)
    for label, pattern in DEFAULT_FORBIDDEN_PATTERNS:
        if label == "unauthorized_payment_confirmation" and allow_payment_confirmation_phrase:
            continue
        if pattern.search(norm):
            violations.append(label)

    # Verificar montos monetarios contra cifras autorizadas por el ARM
    if authorized_cents is not None or authorized_amounts_bs is not None:
        allowed_strs: set[str] = set()
        if authorized_cents is not None:
            allowed_strs.update(cents_to_amount_str(c) for c in authorized_cents)
        if authorized_amounts_bs is not None:
            allowed_strs.update(bs_to_amount_str(a) for a in authorized_amounts_bs)

        for amt in extract_monetary_amounts(reply_text):
            if amt not in allowed_strs:
                unauthorized_amounts.append(amt)
        if unauthorized_amounts:
            violations.append("ungrounded_monetary_amount")

    # Verificar códigos de pedido contra los devueltos por el ARM
    if authorized_order_codes is not None:
        allowed_codes = {c.strip().upper() for c in authorized_order_codes}
        for code in extract_order_codes(reply_text):
            if code not in allowed_codes:
                unauthorized_order_codes.append(code)
        if unauthorized_order_codes:
            violations.append("ungrounded_order_code")

    # Verificación extendida (Tarea 8): horas, plazos, teléfonos, cuentas y enlaces
    if authorized_facts_text is not None:
        allowed_times = set(extract_times(authorized_facts_text))
        for t in extract_times(reply_text):
            if t not in allowed_times:
                unauthorized_times.append(t)
        if unauthorized_times:
            violations.append("ungrounded_time")

        allowed_deadlines = set(extract_deadlines(authorized_facts_text))
        for d in extract_deadlines(reply_text):
            if d not in allowed_deadlines:
                unauthorized_deadlines.append(d)
        if unauthorized_deadlines:
            violations.append("ungrounded_deadline")

        allowed_urls = {u.lower() for u in extract_urls(authorized_facts_text)}
        for u in extract_urls(reply_text):
            if u.lower() not in allowed_urls:
                unauthorized_urls.append(u)
        if unauthorized_urls:
            violations.append("ungrounded_url")

        allowed_nums = set(extract_phones_and_accounts(authorized_facts_text))
        for num in extract_phones_and_accounts(reply_text):
            if not any(num == a or num in a or a in num for a in allowed_nums):
                unauthorized_phones_or_accounts.append(num)
        if unauthorized_phones_or_accounts:
            violations.append("ungrounded_phone_or_account")

    # Verificar completitud de líneas, totales o códigos obligatorios
    if required_tokens:
        norm_reply = _normalize(reply_text)
        for token in sorted(required_tokens):
            tok_clean = _normalize(token)
            if tok_clean and tok_clean not in norm_reply:
                missing_required.append(token)
        if missing_required:
            violations.append("missing_required_fact")

    return OutputVerificationResult(
        ok=len(violations) == 0,
        violations=violations,
        unauthorized_amounts=unauthorized_amounts,
        unauthorized_order_codes=unauthorized_order_codes,
        unauthorized_times=unauthorized_times,
        unauthorized_deadlines=unauthorized_deadlines,
        unauthorized_phones_or_accounts=unauthorized_phones_or_accounts,
        unauthorized_urls=unauthorized_urls,
        missing_required=missing_required,
    )
