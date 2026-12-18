"""Capa 4: Router híbrido (reglas + modelo pequeño JSON) y router de modelos (RF-08)."""

import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, Field

from nova.config import Settings, get_settings
from nova.context.prompts import SPECIALIST_REGISTRY, SpecialistName
from nova.infra.models_gateway import ChatMessage, ModelGateway, ModelUnavailableError
from nova.security.human_destination import is_attention_question

ModelTier = Literal["small", "large"]


class RouteDecision(BaseModel):
    """Resultado de clasificación del router híbrido."""

    route: SpecialistName
    confidence: float = Field(ge=0.0, le=1.0)
    source: Literal["rule", "llm", "fallback"]
    reason: str
    model_tier: ModelTier


def _normalize_text(text: str) -> str:
    """Pasa a minúsculas y remueve tildes para coincidencia estable en español."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_accents).strip()


# Patrones ordenados por prioridad de seguridad y negocio:
# 1) handoff (persona / reclamo legal / amenaza)
# 2) postventa (reembolso, reclamo, devolución, estado de pedido)
# 3) pagos (comprobante, transferencia, yape/plin, ya pagué)
# 4) ventas (pedir, comprar, delivery, cotizar, modificar pedido)
# 5) atencion (catálogo, horarios, políticas, saludos)
# Solo lo inequívoco: una petición explícita de persona o una amenaza legal. Palabras sueltas
# como «robo», «demanda» o «consumidor» silenciaban el agente en preguntas normales de producto.
_PERSON_REQUEST_RE = re.compile(
    r"\b(hablar con (un |una )?(persona|humano|asesor|agente|operador|alguien|vendedor|encargado)|"
    r"pasame con (un |una )?(persona|humano|asesor|vendedor|encargado|alguien)|"
    r"quiero (un |una )?(humano|asesor|persona)|"
    r"atencion humana|prefiero una persona|conectame con|conectar con alguien)\b"
)
_NEGATION_BEFORE_RE = re.compile(r"\b(no|sin)( (quiero|necesito|deseo|hace falta|quisiera))? $")
_LEGAL_RE = re.compile(
    r"\b(abogado|demandar|demandare|denunciar|denunciare|voy a denunciar|denuncia contra|"
    r"indecopi|profeco|sernac|estafa|estafadores|estafaron|fraude)\b"
)


def is_explicit_handoff(norm: str) -> bool:
    """True si el texto (ya normalizado) pide una persona sin negarlo, o amenaza legalmente."""
    if _LEGAL_RE.search(norm):
        return True
    if is_attention_question(norm):
        return False
    for match in _PERSON_REQUEST_RE.finditer(norm):
        if not _NEGATION_BEFORE_RE.search(norm[: match.start()]):
            return True
    return False


_POSTVENTA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(reembolso|devolucion|devolver|reclamo|queja|garantia|"
        r"producto (danado|roto|defectuoso|equivocado|malo)|llego (roto|danado|mal|incompleto)|"
        r"vino (roto|danado|fallado)|no me llego|nunca llego|no ha llegado|"
        r"cancelar (mi )?pedido|anular (mi )?pedido)\b"
    ),
    re.compile(
        r"\b(donde esta mi (pedido|paquete|orden|compra)|estado de mi (pedido|orden|envio)|"
        r"seguimiento de (mi )?(pedido|envio)|cuando llega mi pedido|rastrear|tracking)\b"
    ),
)

_PAGOS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(comprobante|voucher|constancia|captura de pago|baucher|"
        r"ya pague|ya hice el pago|acabo de pagar|hice la transferencia|hice el deposito|"
        r"te envie el pago|adjunto (el )?(pago|comprobante|voucher)|"
        r"numero de operacion|nro de operacion)\b"
    ),
    re.compile(
        r"\b(datos (de|para) (el )?pago|como pago|como puedo pagar|metodos de pago|"
        r"medios de pago|numero de cuenta|cuenta bancaria|yape|plin|qr|codigo qr|"
        r"transferencia|deposito|pagar mi pedido|pagar por)\b"
    ),
)

_VENTAS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(quiero (comprar|pedir|ordenar|llevar|encargar)|hacer un pedido|armar (un )?pedido|"
        r"me llevo|agregar al (pedido|carrito)|modificar mi pedido|cambiar mi pedido|"
        r"cambiar la direccion|cotizar|cotizacion|presupuesto)\b"
    ),
    re.compile(
        r"\b(cuanto cuesta el envio|costo de envio|precio de envio|tarifa de envio|"
        r"hacen delivery|envio a|recojo en tienda|retiro en tienda|despacho a)\b"
    ),
)

_ATENCION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(horario|horarios|a que hora abren|a que hora cierran|ubicacion|donde quedan|"
        r"donde estan|ubicados|direccion de la tienda|catalogo|"
        r"que productos tienen|que venden|tienen stock|"
        r"disponible|precio de|cuanto cuesta|politica de|politicas|"
        r"mejor empresa de envios|recomiendan otra tienda)\b"
    ),
    re.compile(r"^(hola|buenos dias|buenas tardes|buenas noches|buenas|hey|saludos)[!., ]*$"),
)


def _tier_for_route(route: SpecialistName) -> ModelTier:
    """Regla medible RF-08: consultas simples usan modelo pequeño; flujos complejos, grande."""
    if route in ("atencion", "handoff"):
        return "small"
    return "large"


def classify_by_rules(
    text: str,
    *,
    button_reply_id: str | None = None,
    has_image: bool = False,
) -> RouteDecision | None:
    """Etapa 1 del router híbrido: reglas deterministas rápidas de alta precisión."""
    if button_reply_id:
        btn = button_reply_id.lower().strip()
        if "human" in btn or "persona" in btn or "asesor" in btn:
            return RouteDecision(
                route="handoff",
                confidence=1.0,
                source="rule",
                reason=f"button_reply:{btn}",
                model_tier="small",
            )
        if "pago" in btn or "pay" in btn:
            return RouteDecision(
                route="pagos",
                confidence=0.95,
                source="rule",
                reason=f"button_reply:{btn}",
                model_tier="large",
            )
        if "delivery" in btn or "recojo" in btn or "pedido" in btn:
            return RouteDecision(
                route="ventas",
                confidence=0.95,
                source="rule",
                reason=f"button_reply:{btn}",
                model_tier="large",
            )

    norm = _normalize_text(text)

    if is_explicit_handoff(norm):
        return RouteDecision(
            route="handoff",
            confidence=0.98,
            source="rule",
            reason="handoff_keyword",
            model_tier="small",
        )

    if any(p.search(norm) for p in _POSTVENTA_PATTERNS):
        return RouteDecision(
            route="postventa",
            confidence=0.95,
            source="rule",
            reason="postventa_keyword",
            model_tier="large",
        )

    if any(p.search(norm) for p in _PAGOS_PATTERNS):
        return RouteDecision(
            route="pagos",
            confidence=0.95,
            source="rule",
            reason="pagos_keyword",
            model_tier="large",
        )

    if has_image and not any(p.search(norm) for p in _VENTAS_PATTERNS):
        return RouteDecision(
            route="pagos",
            confidence=0.90,
            source="rule",
            reason="image_attachment_default_receipt",
            model_tier="large",
        )

    if any(p.search(norm) for p in _VENTAS_PATTERNS):
        return RouteDecision(
            route="ventas",
            confidence=0.93,
            source="rule",
            reason="ventas_keyword",
            model_tier="large",
        )

    if any(p.search(norm) for p in _ATENCION_PATTERNS):
        return RouteDecision(
            route="atencion",
            confidence=0.92,
            source="rule",
            reason="atencion_keyword",
            model_tier="small",
        )

    return None


class HybridRouter:
    """Router híbrido: reglas primero, modelo pequeño estructurado solo si hay ambigüedad."""

    def __init__(
        self,
        gateway: ModelGateway | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._gateway = gateway
        self._settings = settings or get_settings()

    async def route(
        self,
        text: str,
        *,
        button_reply_id: str | None = None,
        has_image: bool = False,
    ) -> RouteDecision:
        """Clasifica el turno del cliente hacia un especialista controlado."""
        rule_decision = classify_by_rules(
            text,
            button_reply_id=button_reply_id,
            has_image=has_image,
        )
        if rule_decision is not None:
            return rule_decision

        if self._gateway is None:
            return RouteDecision(
                route="atencion",
                confidence=0.5,
                source="fallback",
                reason="no_gateway_default_atencion",
                model_tier="small",
            )

        specialists_desc = "\n".join(
            f"- {name}: {spec.description}" for name, spec in SPECIALIST_REGISTRY.items()
        )
        system_msg = ChatMessage(
            role="system",
            content=(
                "Clasifica el mensaje del cliente en exactamente una ruta del siguiente catálogo:\n"
                f"{specialists_desc}\n\n"
                "Responde SOLO JSON válido con el formato: "
                '{"route": "<nombre>", "reason": "<motivo corto>"}.'
            ),
        )
        user_msg = ChatMessage(role="user", content=text or "(mensaje vacío)")

        try:
            resp = await self._gateway.chat(
                [system_msg, user_msg],
                model=self._settings.ollama_router_model,
                temperature=0.0,
                json_mode=True,
                allow_fallback=False,
            )
            parsed = json.loads(resp.content)
            candidate = str(parsed.get("route", "")).strip().lower()
            if candidate in SPECIALIST_REGISTRY:
                route_name: SpecialistName = candidate
                return RouteDecision(
                    route=route_name,
                    confidence=0.80,
                    source="llm",
                    reason=str(parsed.get("reason") or "llm_router"),
                    model_tier=_tier_for_route(route_name),
                )
        except (ModelUnavailableError, json.JSONDecodeError, ValueError, TypeError):
            pass

        return RouteDecision(
            route="atencion",
            confidence=0.5,
            source="fallback",
            reason="llm_router_fallback_atencion",
            model_tier="small",
        )
