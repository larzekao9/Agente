"""Capa 2: Política de ventana de 24 horas de WhatsApp y manejo de error 131047.

Hecho verificado de Kapso (§3):
- El estado 'active' en Kapso NO garantiza que la ventana de 24 h siga abierta.
- Se debe evaluar last_inbound_at antes de enviar texto libre o botones.
- Si WhatsApp/Kapso rechaza con código 131047, se debe reintentar usando plantilla aprobada.
"""

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

WHATSAPP_WINDOW_HOURS = 24
DEFAULT_SAFETY_MARGIN_MINUTES = 5
ERROR_CODE_WINDOW_CLOSED = "131047"


class DeliveryDecision(BaseModel):
    """Resultado de la evaluación de ventana de 24 h antes de enviar."""

    use_template: bool
    reason: str


def decide_delivery_mode(
    last_inbound_at: datetime | None,
    *,
    now: datetime | None = None,
    safety_margin_minutes: int = DEFAULT_SAFETY_MARGIN_MINUTES,
) -> DeliveryDecision:
    """Decide si se puede enviar texto libre/botones o si se requiere plantilla."""
    if last_inbound_at is None:
        return DeliveryDecision(use_template=True, reason="no_inbound_history")

    current = now or datetime.now(UTC)
    if last_inbound_at.tzinfo is None:
        last_inbound_at = last_inbound_at.replace(tzinfo=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    effective_window = timedelta(hours=WHATSAPP_WINDOW_HOURS) - timedelta(
        minutes=safety_margin_minutes
    )
    elapsed = current - last_inbound_at

    if elapsed >= effective_window:
        return DeliveryDecision(use_template=True, reason="window_expired")

    return DeliveryDecision(use_template=False, reason="window_open")


def is_window_closed_error(error_code: str | int | None, error_message: str = "") -> bool:
    """Detecta el rechazo 131047 (ventana de 24 h cerrada en WhatsApp/Kapso)."""
    if error_code is not None and str(error_code).strip() == ERROR_CODE_WINDOW_CLOSED:
        return True
    return ERROR_CODE_WINDOW_CLOSED in error_message
