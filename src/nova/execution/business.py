"""Datos del negocio (rubro, delivery) que cambian cómo contesta el agente."""

from nova.arm.client import ArmApiError, ArmUnavailableError, OrderSystem
from nova.arm.schemas import SalidaInformacionNegocio

NO_DELIVERY_REPLY = "Por ahora no hacemos delivery: solo recojo en tienda."


async def business_info(arm: OrderSystem, tenant_id: str) -> SalidaInformacionNegocio | None:
    """`None` si el ARM no responde o el cliente no expone la operación."""
    getter = getattr(arm, "get_public_info", None) or getattr(arm, "get_business_info", None)
    if getter is None:
        return None
    try:
        info = await getter(tenant_id=tenant_id)
    except (ArmApiError, ArmUnavailableError):
        return None
    return info if isinstance(info, SalidaInformacionNegocio) else None


async def delivery_offered(arm: OrderSystem, tenant_id: str) -> bool:
    """Sin dato se asume que sí: el ARM rechaza igual un pedido con delivery no ofrecido."""
    info = await business_info(arm, tenant_id)
    return info is None or info.delivery
