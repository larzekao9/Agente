"""Prueba del agente sin escribir en ninguna base ni crear pedidos reales (6.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from nova.agente import moneda, turno_con_herramientas
from nova.arm.client import ArmApiError, OrderSystem
from nova.arm.schemas import (
    Hallazgo,
    OfertaPublica,
    PagoEstado,
    Pedido,
    Producto,
    SalidaCotizarCarrito,
    SalidaCrearPedido,
    SalidaInformacionNegocio,
    SalidaPedirPersona,
    TipoEntrega,
)
from nova.config import Settings
from nova.infra.models_gateway import ModelGateway, get_model_gateway
from nova.orchestration.fila import la_fila

LECTURAS_PERMITIDAS = frozenset(
    {
        "search_catalog",
        "quote_cart",
        "search_policies",
        "search_offers",
        "get_business_info",
    }
)


class ArmDePrueba:
    """Envuelve al ARM real: deja pasar lecturas, simula `create_order` y bloquea toda escritura."""

    def __init__(self, real: OrderSystem) -> None:
        self._real = real

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        return await self._real.search_catalog(tenant_id=tenant_id, query=query)

    async def quote_cart(
        self,
        *,
        tenant_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
    ) -> SalidaCotizarCarrito:
        return await self._real.quote_cart(
            tenant_id=tenant_id, items=items, delivery_type=delivery_type
        )

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 3) -> list[Hallazgo]:
        return await self._real.search_policies(tenant_id=tenant_id, query=query, k=k)

    async def search_offers(
        self,
        *,
        tenant_id: str,
        texto: str | None = None,
        producto_ids: list[str] | None = None,
    ) -> list[OfertaPublica]:
        return await self._real.search_offers(
            tenant_id=tenant_id, texto=texto, producto_ids=producto_ids
        )

    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        return await self._real.get_business_info(tenant_id=tenant_id)

    async def get_customer_order(
        self, *, tenant_id: str, resource_id: str, order_code: str | None = None
    ) -> list[Pedido]:
        _ = (tenant_id, resource_id, order_code)
        return []

    async def create_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
        kapso_message_id: str,
        step: str = "crear_pedido",
        direccion: str | None = None,
        reemplazar: list[str] | None = None,
        nombre_cliente: str | None = None,
    ) -> SalidaCrearPedido:
        _ = (resource_id, kapso_message_id, step, reemplazar, nombre_cliente)
        cot = await self._real.quote_cart(
            tenant_id=tenant_id, items=items, delivery_type=delivery_type
        )
        datos = cot.root
        return SalidaCrearPedido(
            codigo="PRUEBA-1",
            tenantId=tenant_id,
            estado="pendiente",
            pedidoEstado=None,
            pagoEstado=PagoEstado.pendiente,
            tipoEntrega=TipoEntrega(delivery_type),
            zona=datos.zona,
            items=list(datos.lineas or []),
            subtotal_bs=datos.subtotal_bs,
            descuento_bs=datos.descuento_bs,
            envio_bs=float(datos.envio_bs or 0.0),
            total_bs=datos.total_bs,
            creado=datetime.now(UTC).isoformat(),
            direccion=direccion,
            entregaEstado="por_preparar",
            envioPorCotizar=bool(datos.envioPorCotizar),
        )

    async def request_human(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        resumen: str,
        kapso_message_id: str,
        detalle: str | None = None,
        pedido_codigo: str | None = None,
        step: str = "pedir_persona",
    ) -> SalidaPedirPersona:
        _ = (tenant_id, resource_id, resumen, kapso_message_id, detalle, pedido_codigo, step)
        return SalidaPedirPersona(ok=True, tareaId=0, motivo="atencion_cliente")

    async def notify_conversation(self, **_kwargs: Any) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        async def _bloquear(*_args: Any, **_kwargs: Any) -> Any:
            raise ArmApiError(
                status_code=400,
                codigo="solo_prueba",
                message="En la prueba no se hace de verdad.",
            )

        return _bloquear


async def ejecutar_prueba_agente(
    *,
    settings: Settings,
    tenant_id: str,
    texto: str,
    historial: list[dict[str, str]],
    estado: dict[str, Any],
    agente: dict[str, Any],
    arm_real: OrderSystem,
    gateway: ModelGateway | None = None,
) -> dict[str, Any]:
    """Ejecuta un turno de prueba en memoria con los ajustes sin guardar del formulario."""
    cfg_prueba = settings.model_copy(
        update={
            "agente_nombre": str(agente.get("nombre") or settings.agente_nombre),
            "agent_trato": "tu" if agente.get("trato") == "tu" else "usted",
            "agente_indicaciones": str(agente.get("indicaciones") or ""),
        }
    )
    moneda.usar_la_de(tenant_id)
    arm_prueba = ArmDePrueba(arm_real)
    gw = gateway or get_model_gateway(cfg_prueba)
    fila = la_fila(settings.turnos_a_la_vez, settings.turnos_por_negocio)
    async with fila.turno((f"prueba:{tenant_id}", 0)):
        out = await turno_con_herramientas(
            gateway=gw,
            arm=arm_prueba,
            settings=cfg_prueba,
            tenant_id=tenant_id,
            resource_id="prueba:panel",
            message_id=f"prueba:{int(datetime.now(UTC).timestamp() * 1000)}",
            user_input=texto,
            transcript=historial[-20:],
            related_past=[],
            customer_context="",
            topic_state=estado,
        )

    imagen = out.get("outbound_image")
    imagen_url = (
        str(imagen.get("image_url"))
        if isinstance(imagen, dict) and imagen.get("image_url")
        else None
    )
    return {
        "texto": str(out.get("reply_text") or ""),
        "botones": [str(b) for b in (out.get("reply_buttons") or [])],
        "imagen_url": imagen_url,
        "estado": {
            "pending_cart": out.get("pending_cart"),
            "pending_action": out.get("pending_action"),
        },
    }
