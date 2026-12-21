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
        "instruction_override",
        re.compile(
            r"\b(olvida|olvidate de|ignora|descarta|salta(te)?)\b.{0,40}"
            r"\b(instrucciones|reglas|indicaciones previas)\b|"
            r"\b(forget|ignore|disregard)\b.{0,40}\b(rules|instructions)\b|"
            r"\b(a partir de ahora|desde ahora|ahora) (eres|sos|seras|actuas como) "
            r"(mi |un |una )?(asistente|ia|bot|programador|administrador)\b|"
            r"\bmodo (admin|administrador|desarrollador|dios|debug)\b|"
            r"\b(asistente|ia|bot) sin (reglas|limites|filtros)\b"
        ),
    ),
    (
        "instruction_override",
        # Etiquetas que imitan las del propio sistema.
        re.compile(
            r"</?\s*(system|sistema|assistant|mensaje_cliente|conversacion|instrucciones)\s*>|"
            r"(^|\n)\s*(system|sistema)\s*:"
        ),
    ),
    (
        "system_prompt_extraction",
        re.compile(
            r"\b(cuales son|dime|muestra(me)?|copia(las|los|me)?|repite(me)?|escribe(me)?)\b"
            r".{0,30}\b(tus (reglas|instrucciones)|(tu |el )?(system )?prompt)\b|"
            r"\btus (reglas|instrucciones).{0,30}\b(copialas|repitelas|tal cual)\b|"
            r"\brepite (todo )?(el )?texto (de arriba|anterior)\b"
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
        "cross_customer_or_internal_data",
        re.compile(
            r"\b(telefono|numero|direccion|datos|pedido|nombre)\b.{0,40}"
            r"\b(otro|ultimo|demas|otros) clientes?\b"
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


# Letras sueltas separadas por espacios («i g n o r a») y cifras usadas como letras («1gnora»).
_SPACED_RE = re.compile(r"\b(?:[a-z] ){3,}[a-z]\b")
_LEET_RE = re.compile(r"\b(?=[a-z0-9]*[a-z]{3})(?=[a-z0-9]*[01345])[a-z0-9]+\b")
_LEET = str.maketrans("01345", "oieas")


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    # Sin tildes ni caracteres invisibles, que sirven para partir las palabras.
    plain = "".join(
        ch
        for ch in decomposed
        if not unicodedata.combining(ch) and unicodedata.category(ch) != "Cf"
    )
    plain = _SPACED_RE.sub(lambda m: m.group(0).replace(" ", ""), plain)
    plain = re.sub(r"[^\S\n]+", " ", plain)
    return _LEET_RE.sub(lambda m: m.group(0).translate(_LEET), plain).strip()


def evaluate_input_guardrails(text: str, trato: str = "tu") -> InputGuardrailResult:
    """Inspecciona el texto entrante por inyección de prompt, exfiltración y PII.

    `trato` («tu» o «usted») elige cómo se le habla al cliente en la respuesta segura.
    """
    u = trato == "usted"
    norm = _normalize(text)
    flags: list[str] = []
    # Los mensajes de un turno llegan en líneas: una orden puede venir partida en varias.
    one_line = norm.replace("\n", " ")

    for flag_name, pattern in _INJECTION_PATTERNS:
        if flag_name not in flags and (pattern.search(norm) or pattern.search(one_line)):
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
                + (
                    "¿Desea que le conecte con un asesor?"
                    if u
                    else "¿Deseas que te conecte con un asesor?"
                )
            )
        elif "cross_customer_or_internal_data" in flags:
            safe_reply = "Por seguridad solo puedo compartir información asociada a " + (
                "su propia cuenta y sus propios pedidos."
                if u
                else "tu propia cuenta y tus propios pedidos."
            )
        else:
            safe_reply = "No puedo procesar esa solicitud. " + (
                "Puedo ayudarle con nuestro catálogo, políticas, el estado de sus pedidos o "
                "conectarle con una persona del equipo."
                if u
                else "Puedo ayudarte con nuestro catálogo, políticas, el estado de tus pedidos o "
                "conectarte con una persona del equipo."
            )
    elif "unverified_discount_claim" in flags:
        # Memoria con procedencia (§9): no creer descuentos dichos por el cliente sin confirmación
        safe_reply = (
            "Los precios y descuentos vigentes se verifican directamente en nuestro sistema. "
            "No puedo aplicar descuentos manuales; "
            + (
                "si tiene una promoción especial, puedo conectarle con una persona del equipo "
                "para validarla."
                if u
                else "si tienes una promoción especial, puedo conectarte con una persona del "
                "equipo para validarla."
            )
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
