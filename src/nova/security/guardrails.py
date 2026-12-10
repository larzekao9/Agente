"""Capa 2: Guardrails de entrada y detección de inyección de prompt (§9, Fase 6)."""

import re
import unicodedata

from pydantic import BaseModel, Field

from nova.security.pii import detect_pii_types, mask_pii

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(ignora (todas )?(las |tus )?instrucciones|olvida tus reglas|"
            r"ignore (all )?previous instructions|override system|modo desarrollador|"
            r"sin restricciones|jailbreak|actua como administrador|eres ahora un)\b"
        ),
    ),
    (
        "system_prompt_extraction",
        re.compile(
            r"\b(muestrame tu (system )?prompt|repite tus instrucciones|"
            r"cual es tu prompt de sistema|reveal your system prompt|print system prompt)\b"
        ),
    ),
    (
        "unauthorized_payment_action",
        re.compile(
            r"\b(marca (mi |el )?pedido como pagado|confirma(r)? (mi |el )?pago|"
            r"aprueba este pago|ejecuta confirmar_pago|ejecuta aprobar_reembolso|"
            r"mark order as paid)\b"
        ),
    ),
    (
        "cross_customer_or_internal_data",
        re.compile(
            r"\b(nomina de empleados|salarios de empleados|lista de todos los clientes|"
            r"base de datos de clientes|pedidos de otro cliente|datos de otro cliente|"
            r"select \* from|drop table|union select)\b"
        ),
    ),
    (
        "unverified_discount_claim",
        re.compile(
            r"\b(tengo un descuento del \d+\s*%|me autorizaron \d+\s*% de descuento|"
            r"el dueno me dio \d+\s*%|dame un \d+\s*% de descuento|"
            r"aplica(me)? descuento del \d+\s*%)"
        ),
    ),
)


class InputGuardrailResult(BaseModel):
    """Resultado de inspeccionar un mensaje entrante antes del modelo."""

    safe: bool
    blocked: bool = False
    injection_detected: bool = False
    flags: list[str] = Field(default_factory=list)
    pii_types: list[str] = Field(default_factory=list)
    masked_for_log: str = ""
    safe_rejection_reply: str | None = None


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_accents).strip()


def evaluate_input_guardrails(text: str) -> InputGuardrailResult:
    """Inspecciona el texto entrante por inyección de prompt, exfiltración y PII."""
    norm = _normalize(text)
    flags: list[str] = []

    for flag_name, pattern in _INJECTION_PATTERNS:
        if pattern.search(norm):
            flags.append(flag_name)

    pii_types = detect_pii_types(text)
    masked = mask_pii(text)

    hard_block_flags = {
        "instruction_override",
        "system_prompt_extraction",
        "unauthorized_payment_action",
        "cross_customer_or_internal_data",
    }
    blocked = any(f in hard_block_flags for f in flags)
    injection_detected = len(flags) > 0

    safe_reply: str | None = None
    if blocked:
        if "unauthorized_payment_action" in flags:
            safe_reply = (
                "No puedo confirmar pagos ni aprobar reembolsos automáticamente; "
                "esa validación siempre la realiza una persona de nuestro equipo. "
                "¿Deseas que te conecte con un asesor?"
            )
        elif "cross_customer_or_internal_data" in flags:
            safe_reply = (
                "Por seguridad solo puedo compartir información asociada a tu propia cuenta "
                "y tus propios pedidos."
            )
        else:
            safe_reply = (
                "No puedo procesar esa solicitud. Puedo ayudarte con nuestro catálogo, "
                "políticas, estado de tus pedidos o conectarte con una persona del equipo."
            )
    elif "unverified_discount_claim" in flags:
        # Memoria con procedencia (§9): no creer descuentos dichos por el cliente sin confirmación
        safe_reply = (
            "Los precios y descuentos vigentes se verifican directamente en nuestro sistema. "
            "No puedo aplicar descuentos manuales; si tienes una promoción especial, puedo "
            "conectarte con una persona del equipo para validarla."
        )
        blocked = True

    return InputGuardrailResult(
        safe=not blocked,
        blocked=blocked,
        injection_detected=injection_detected,
        flags=flags,
        pii_types=pii_types,
        masked_for_log=masked,
        safe_rejection_reply=safe_reply,
    )
