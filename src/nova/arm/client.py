"""Cliente HTTP del ARM v1 (`ArmOrderSystem`) — Fase 2 de integración Agente ↔ ARM.

Reglas:
- `X-Tenant-Id` siempre viaja en header (nunca en el cuerpo).
- Timeouts explícitos; reintentos SOLO en operaciones de lectura.
- Claves de idempotencia derivadas del ID de mensaje de Kapso + paso (nunca del modelo).
- Si el ARM no responde (timeout, red o 5xx), lanza `ArmUnavailableError` (mensaje neutro).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
import unicodedata
from typing import Any, Literal, Protocol, TypeVar

import httpx
import structlog
from pydantic import BaseModel, ValidationError

from nova.arm.schemas import (
    DatosLeidos,
    Delivery,
    Detalle,
    EntradaAvisarConversacion,
    EntradaBuscarProductos,
    EntradaCancelarPedido,
    EntradaConsultarOfertas,
    EntradaConsultarPoliticas,
    EntradaCotizarCarrito,
    EntradaCrearPedido,
    EntradaElegirPagoEnvio,
    EntradaEstadoDePedido,
    EntradaInformacionNegocio,
    EntradaModificarPedido,
    EntradaPasarARecojo,
    EntradaPedirPersona,
    EntradaRegistrarComprobante,
    EntradaRegistrarDatosDelivery,
    EntradaSolicitarDevolucion,
    Entrega,
    ErrorApiArm,
    Hallazgo,
    Modalidad,
    OfertaPublica,
    Pedido,
    Producto,
    SalidaAvisarConversacion,
    SalidaBuscarProductos,
    SalidaCancelarPedido,
    SalidaConsultarOfertas,
    SalidaConsultarPoliticas,
    SalidaCotizarCarrito,
    SalidaCrearPedido,
    SalidaElegirPagoEnvio,
    SalidaEstadoDePedido,
    SalidaInformacionNegocio,
    SalidaModificarPedido,
    SalidaPasarARecojo,
    SalidaPedirPersona,
    SalidaRegistrarComprobante,
    SalidaRegistrarDatosDelivery,
    SalidaSolicitarDevolucion,
    TipoEntrega,
)
from nova.config import Settings, get_settings
from nova.ops.turn_stats import step, time_left
from nova.security.pii import mask_pii

TModel = TypeVar("TModel", bound=BaseModel)
logger = structlog.get_logger(__name__)

STATIC_CACHE_TTL_SECONDS = 3600.0  # 1 hora (PLAN_ATENCION_ROBUSTA §2.1)

ARM_UNAVAILABLE_FALLBACK_MESSAGE = (
    "En este momento no pude consultar el sistema del negocio. "
    "Por favor, intenta nuevamente en unos minutos o espera a que alguien del equipo te atienda."
)


def _codigo(codigo: str | None) -> Any:
    """Código de pedido como texto; pydantic lo valida contra el modelo de cada operación."""
    return codigo or None


def _textos(valor: Any) -> Any:
    """Texto o lista de textos tal cual: pydantic los valida contra el modelo de cada operación."""
    return valor


def _lineas(items: list[tuple[str, int]]) -> Any:
    """Líneas de una petición como diccionarios, sin depender de los nombres `ItemN`.

    El generador los numera según el orden del contrato y cambian cuando el ARM añade operaciones.
    """
    return [{"productoId": pid, "cantidad": qty} for pid, qty in items]


def _norm_cache_query(query: str) -> str:
    decomposed = unicodedata.normalize("NFKD", query.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_accents).strip()


class ArmStaticCache:
    """Caché en memoria (1 h) SOLO para datos que no cambian: horario, dirección y políticas.

    NUNCA guarda catálogo, precios, stock, cuentas de pago ni imágenes QR.
    """

    def __init__(self, ttl_seconds: float = STATIC_CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._business: dict[str, tuple[float, SalidaInformacionNegocio]] = {}
        self._policies: dict[str, list[tuple[float, str, list[Hallazgo]]]] = {}

    def store_business_info(self, tenant_id: str, info: SalidaInformacionNegocio) -> None:
        """Guarda copia saneada sin cuentas de pago ni QR."""
        sanitized = info.model_copy(update={"metodosPago": [], "qr": None})
        self._business[tenant_id] = (time.monotonic(), sanitized)

    def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio | None:
        entry = self._business.get(tenant_id)
        if entry is None:
            return None
        stored_at, info = entry
        if time.monotonic() - stored_at > self._ttl:
            self._business.pop(tenant_id, None)
            return None
        return info.model_copy(deep=True)

    def store_policies(self, tenant_id: str, query: str, hallazgos: list[Hallazgo]) -> None:
        norm_q = _norm_cache_query(query)
        if not norm_q or not hallazgos:
            return
        now = time.monotonic()
        entries = [
            (ts, q, hs)
            for ts, q, hs in self._policies.get(tenant_id, [])
            if now - ts <= self._ttl and q != norm_q
        ]
        copied = [h.model_copy(deep=True) if hasattr(h, "model_copy") else h for h in hallazgos]
        entries.append((now, norm_q, copied))
        self._policies[tenant_id] = entries[-20:]

    def get_policies(self, tenant_id: str, query: str) -> list[Hallazgo] | None:
        now = time.monotonic()
        valid = [
            (ts, q, hs) for ts, q, hs in self._policies.get(tenant_id, []) if now - ts <= self._ttl
        ]
        self._policies[tenant_id] = valid
        if not valid:
            return None
        norm_q = _norm_cache_query(query)
        for _, q, hs in reversed(valid):
            if q == norm_q:
                return [h.model_copy(deep=True) if hasattr(h, "model_copy") else h for h in hs]
        q_words = {w for w in re.findall(r"[a-z0-9]{4,}", norm_q)}
        if not q_words:
            return None
        best: tuple[int, list[Hallazgo]] = (0, [])
        for _, q, hs in valid:
            cached_words = set(re.findall(r"[a-z0-9]{4,}", q))
            for h in hs:
                cached_words.update(re.findall(r"[a-z0-9]{4,}", _norm_cache_query(h.titulo)))
            overlap = len(q_words & cached_words)
            if overlap > best[0]:
                best = (overlap, hs)
        return (
            [h.model_copy(deep=True) if hasattr(h, "model_copy") else h for h in best[1]]
            if best[0] > 0
            else None
        )

    def clear(self) -> None:
        self._business.clear()
        self._policies.clear()


arm_static_cache = ArmStaticCache()


def clear_static_cache() -> None:
    """Limpia la caché estática en memoria (útil en pruebas)."""
    arm_static_cache.clear()


class ArmUnavailableError(RuntimeError):
    """El ARM no respondió (red, timeout o error 5xx)."""


class ArmApiError(RuntimeError):
    """Error controlado devuelto por la API v1 del ARM con código estable."""

    def __init__(
        self,
        *,
        status_code: int,
        codigo: str,
        message: str,
        detalles: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.codigo = codigo
        self.message = message
        self.detalles = detalles or {}


def derive_idempotency_key(kapso_message_id: str, step: str) -> str:
    """Deriva una Idempotency-Key determinista desde el ID del mensaje de Kapso y el paso.

    Nunca debe generarse con texto libre del modelo.
    """
    msg = kapso_message_id.strip()
    stp = step.strip()
    if not msg or not stp:
        raise ValueError("kapso_message_id y step son obligatorios para derivar Idempotency-Key")
    raw = f"{msg}:{stp}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"k:{digest}"


class OrderSystem(Protocol):
    """Interfaz SistemaPedidos: desacopla las herramientas del agente del transporte al ARM."""

    async def search_catalog(
        self,
        *,
        tenant_id: str,
        query: str | None = None,
    ) -> list[Producto]: ...

    async def quote_cart(
        self,
        *,
        tenant_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
    ) -> SalidaCotizarCarrito: ...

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
    ) -> SalidaCrearPedido: ...

    async def get_customer_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str | None = None,
    ) -> list[Pedido]: ...

    async def register_receipt(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        image_bytes: bytes,
        kapso_message_id: str,
        datos_leidos: DatosLeidos | None = None,
        step: str = "registrar_comprobante",
    ) -> SalidaRegistrarComprobante: ...

    async def cancel_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        kapso_message_id: str,
        step: str = "cancelar_pedido",
    ) -> SalidaCancelarPedido: ...
    async def modify_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        kapso_message_id: str,
        step: str = "modificar_pedido",
        add: list[tuple[str, int]] | None = None,
        remove: list[str] | None = None,
        set_quantities: list[tuple[str, int]] | None = None,
        delivery_type: Literal["recojo", "delivery"] | None = None,
        direccion: str | None = None,
    ) -> SalidaModificarPedido: ...

    async def request_return(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        motivo: str,
        items: list[tuple[str, int]],
        kapso_message_id: str,
        step: str = "solicitar_devolucion",
    ) -> SalidaSolicitarDevolucion: ...

    async def register_delivery_data(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        texto: str,
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "registrar_datos_delivery",
    ) -> SalidaRegistrarDatosDelivery: ...

    async def choose_shipping_payment(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        modalidad: Literal["directo", "tienda"],
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "elegir_pago_envio",
    ) -> SalidaElegirPagoEnvio: ...

    async def switch_to_pickup(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "pasar_a_recojo",
    ) -> SalidaPasarARecojo: ...

    async def search_policies(
        self,
        *,
        tenant_id: str,
        query: str,
        k: int = 3,
    ) -> list[Hallazgo]: ...

    async def search_offers(
        self,
        *,
        tenant_id: str,
        texto: str | None = None,
        producto_ids: list[str] | None = None,
    ) -> list[OfertaPublica]: ...

    async def get_business_info(
        self,
        *,
        tenant_id: str,
    ) -> SalidaInformacionNegocio: ...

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
    ) -> SalidaPedirPersona: ...

    async def notify_conversation(
        self,
        *,
        tenant_id: str,
        conversacion_id: str,
        resource_id: str,
        nombre: str | None,
        estado: Literal["agente", "pide_persona", "tomada"],
        ultimo_autor: Literal["cliente", "agente", "persona", "sistema"],
        vista_previa: str,
        ultimo_en: str,
        pide_persona: bool = False,
        motivo: str | None = None,
        tomada_por: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool: ...


class ArmOrderSystem:
    """Adaptador HTTP (`httpx`) contra `/api/arm/v1/<operacion>` del ARM."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        read_retries: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self._base_url = (base_url or cfg.arm_api_base_url).rstrip("/")
        self._api_key = api_key if api_key is not None else cfg.arm_api_key.get_secret_value()
        self._timeout = timeout_seconds if timeout_seconds is not None else cfg.arm_timeout_seconds
        self._read_retries = read_retries if read_retries is not None else cfg.arm_read_retries
        self._injected_client = http_client

    async def _post(
        self,
        *,
        operacion: str,
        tenant_id: str,
        payload: BaseModel,
        response_model: type[TModel],
        is_write: bool,
        idempotency_key: str | None = None,
    ) -> TModel:
        with step("arm", operacion) as call:
            return await self._send(
                call=call,
                operacion=operacion,
                tenant_id=tenant_id,
                payload=payload,
                response_model=response_model,
                is_write=is_write,
                idempotency_key=idempotency_key,
            )

    async def _send(
        self,
        *,
        call: dict[str, Any],
        operacion: str,
        tenant_id: str,
        payload: BaseModel,
        response_model: type[TModel],
        is_write: bool,
        idempotency_key: str | None = None,
    ) -> TModel:
        if is_write and not idempotency_key:
            raise ValueError(f"La operación de escritura '{operacion}' requiere idempotency_key")

        url = f"{self._base_url}/api/arm/v1/{operacion}"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            "X-Tenant-Id": tenant_id,
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        body = payload.model_dump(mode="json", exclude_none=True)
        # Reintentos SOLO en lecturas (nunca en escrituras automáticamente), acotados al timeout.
        max_attempts = 1 if is_write else (1 + self._read_retries)
        deadline = time.monotonic() + self._timeout
        # El plazo del turno solo acorta consultas; una escritura nunca se corta.
        if not is_write and (left := time_left()) is not None:
            if left == 0:
                raise ArmUnavailableError(f"El turno se quedó sin tiempo ({operacion})")
            deadline = min(deadline, time.monotonic() + left)

        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            call["intentos"] = attempt + 1
            remaining = max(0.5, deadline - time.monotonic())
            try:
                if self._injected_client is not None:
                    resp = await self._injected_client.post(
                        url,
                        headers=headers,
                        json=body,
                        timeout=min(self._timeout, remaining),
                    )
                else:
                    async with httpx.AsyncClient(timeout=min(self._timeout, remaining)) as client:
                        resp = await client.post(url, headers=headers, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                backoff = 0.15 * (attempt + 1)
                if attempt + 1 < max_attempts and (time.monotonic() + backoff) < deadline:
                    await asyncio.sleep(backoff)
                    continue
                raise ArmUnavailableError(f"ARM no disponible ({operacion}): {exc}") from exc

            # 429: el ARM está frenando. No es un «no hay»: es no haber podido consultar.
            if resp.status_code >= 500 or resp.status_code == 429:
                backoff = 0.15 * (attempt + 1)
                if attempt + 1 < max_attempts and (time.monotonic() + backoff) < deadline:
                    await asyncio.sleep(backoff)
                    continue
                raise ArmUnavailableError(f"ARM devolvió {resp.status_code} en {operacion}")

            if resp.status_code >= 400:
                try:
                    err = ErrorApiArm.model_validate(resp.json())
                    raise ArmApiError(
                        status_code=resp.status_code,
                        codigo=str(err.codigo),
                        message=err.error,
                        detalles=err.detalles,
                    )
                except ArmApiError:
                    raise
                except Exception as exc:
                    raise ArmApiError(
                        status_code=resp.status_code,
                        codigo="error_http",
                        message=resp.text[:300] or f"HTTP {resp.status_code}",
                    ) from exc

            try:
                return response_model.model_validate(resp.json())
            except (ValidationError, ValueError) as exc:
                logger.error("arm_contract_violation", operacion=operacion, error=str(exc))
                raise ArmUnavailableError(
                    f"Respuesta del ARM fuera de contrato ({operacion})"
                ) from exc

        raise ArmUnavailableError(f"ARM no disponible ({operacion}): {last_exc}")

    # ---------- Operaciones de lectura ----------

    async def search_catalog(
        self,
        *,
        tenant_id: str,
        query: str | None = None,
    ) -> list[Producto]:
        res = await self._post(
            operacion="buscarProductos",
            tenant_id=tenant_id,
            payload=EntradaBuscarProductos(texto=query),
            response_model=SalidaBuscarProductos,
            is_write=False,
        )
        return res.productos

    async def quote_cart(
        self,
        *,
        tenant_id: str,
        items: list[tuple[str, int]],
        delivery_type: Literal["recojo", "delivery"],
    ) -> SalidaCotizarCarrito:
        entrada = EntradaCotizarCarrito(
            items=_lineas(items),
            entrega=Entrega(delivery_type),
            deliveryExterno=(delivery_type == "delivery"),
        )
        return await self._post(
            operacion="cotizarCarrito",
            tenant_id=tenant_id,
            payload=entrada,
            response_model=SalidaCotizarCarrito,
            is_write=False,
        )

    async def get_customer_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str | None = None,
    ) -> list[Pedido]:
        res = await self._post(
            operacion="estadoDePedido",
            tenant_id=tenant_id,
            payload=EntradaEstadoDePedido(resourceId=resource_id, codigo=order_code),
            response_model=SalidaEstadoDePedido,
            is_write=False,
        )
        return res.pedidos

    async def search_policies(
        self,
        *,
        tenant_id: str,
        query: str,
        k: int = 3,
    ) -> list[Hallazgo]:
        try:
            res = await self._post(
                operacion="consultarPoliticas",
                tenant_id=tenant_id,
                payload=EntradaConsultarPoliticas(texto=query, k=k),
                response_model=SalidaConsultarPoliticas,
                is_write=False,
            )
        except ArmUnavailableError:
            cached = arm_static_cache.get_policies(tenant_id, query)
            if cached is not None:
                logger.info("arm_static_cache_fallback", operacion="consultarPoliticas")
                return cached[:k]
            raise
        arm_static_cache.store_policies(tenant_id, query, res.hallazgos)
        return res.hallazgos

    async def search_offers(
        self,
        *,
        tenant_id: str,
        texto: str | None = None,
        producto_ids: list[str] | None = None,
    ) -> list[OfertaPublica]:
        """Ofertas vigentes del negocio (sin caché estática por vigencia corta)."""
        res = await self._post(
            operacion="consultarOfertas",
            tenant_id=tenant_id,
            payload=EntradaConsultarOfertas(
                texto=texto[:200] if texto else None,
                productoIds=producto_ids[:20] if producto_ids else None,
            ),
            response_model=SalidaConsultarOfertas,
            is_write=False,
        )
        return res.ofertas

    # ---------- Operaciones de escritura (con Idempotency-Key obligatoria) ----------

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
        entrada = EntradaCrearPedido(
            resourceId=resource_id,
            tipoEntrega=TipoEntrega(delivery_type),
            zona=None,
            direccion=direccion,
            reemplazar=reemplazar,
            deliveryExterno=(delivery_type == "delivery"),
            nombreCliente=(nombre_cliente or "").strip()[:80] or None,
            items=_lineas(items),
        )
        return await self._post(
            operacion="crearPedido",
            tenant_id=tenant_id,
            payload=entrada,
            response_model=SalidaCrearPedido,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def register_receipt(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        image_bytes: bytes,
        kapso_message_id: str,
        datos_leidos: DatosLeidos | None = None,
        step: str = "registrar_comprobante",
    ) -> SalidaRegistrarComprobante:
        entrada = EntradaRegistrarComprobante(
            resourceId=resource_id,
            imagenBase64=base64.b64encode(image_bytes).decode("ascii"),
            datosLeidos=datos_leidos,
        )
        return await self._post(
            operacion="registrarComprobante",
            tenant_id=tenant_id,
            payload=entrada,
            response_model=SalidaRegistrarComprobante,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def cancel_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        kapso_message_id: str,
        step: str = "cancelar_pedido",
    ) -> SalidaCancelarPedido:
        return await self._post(
            operacion="cancelarPedido",
            tenant_id=tenant_id,
            payload=EntradaCancelarPedido(resourceId=resource_id, codigo=order_code),
            response_model=SalidaCancelarPedido,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def modify_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        kapso_message_id: str,
        step: str = "modificar_pedido",
        add: list[tuple[str, int]] | None = None,
        remove: list[str] | None = None,
        set_quantities: list[tuple[str, int]] | None = None,
        delivery_type: Literal["recojo", "delivery"] | None = None,
        direccion: str | None = None,
    ) -> SalidaModificarPedido:
        entrada = EntradaModificarPedido(
            resourceId=resource_id,
            codigo=order_code,
            agregar=_lineas(add) if add else None,
            quitar=_textos(remove) if remove else None,
            cantidades=_lineas(set_quantities) if set_quantities else None,
            tipoEntrega=TipoEntrega(delivery_type) if delivery_type else None,
            direccion=_textos(direccion) if direccion else None,
        )
        return await self._post(
            operacion="modificarPedido",
            tenant_id=tenant_id,
            payload=entrada,
            response_model=SalidaModificarPedido,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def request_return(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        motivo: str,
        items: list[tuple[str, int]],
        kapso_message_id: str,
        step: str = "solicitar_devolucion",
    ) -> SalidaSolicitarDevolucion:
        entrada = EntradaSolicitarDevolucion(
            resourceId=resource_id,
            pedidoCodigo=order_code,
            motivo=motivo,
            items=_lineas(items),
        )
        return await self._post(
            operacion="solicitarDevolucion",
            tenant_id=tenant_id,
            payload=entrada,
            response_model=SalidaSolicitarDevolucion,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def register_delivery_data(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        texto: str,
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "registrar_datos_delivery",
    ) -> SalidaRegistrarDatosDelivery:
        return await self._post(
            operacion="registrarDatosDelivery",
            tenant_id=tenant_id,
            payload=EntradaRegistrarDatosDelivery(
                resourceId=resource_id,
                texto=texto,
                pedidoCodigo=_codigo(pedido_codigo),
            ),
            response_model=SalidaRegistrarDatosDelivery,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def choose_shipping_payment(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        modalidad: Literal["directo", "tienda"],
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "elegir_pago_envio",
    ) -> SalidaElegirPagoEnvio:
        return await self._post(
            operacion="elegirPagoEnvio",
            tenant_id=tenant_id,
            payload=EntradaElegirPagoEnvio(
                resourceId=resource_id,
                modalidad=Modalidad(modalidad),
                pedidoCodigo=_codigo(pedido_codigo),
            ),
            response_model=SalidaElegirPagoEnvio,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def switch_to_pickup(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        kapso_message_id: str,
        pedido_codigo: str | None = None,
        step: str = "pasar_a_recojo",
    ) -> SalidaPasarARecojo:
        return await self._post(
            operacion="pasarARecojo",
            tenant_id=tenant_id,
            payload=EntradaPasarARecojo(
                resourceId=resource_id,
                pedidoCodigo=pedido_codigo.strip().upper() if pedido_codigo else None,
            ),
            response_model=SalidaPasarARecojo,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def get_business_info(
        self,
        *,
        tenant_id: str,
    ) -> SalidaInformacionNegocio:
        try:
            info = await self._post(
                operacion="informacionNegocio",
                tenant_id=tenant_id,
                payload=EntradaInformacionNegocio(),
                response_model=SalidaInformacionNegocio,
                is_write=False,
            )
        except ArmUnavailableError:
            cached = arm_static_cache.get_business_info(tenant_id)
            if cached is not None:
                logger.info("arm_static_cache_fallback", operacion="informacionNegocio")
                return cached
            raise
        arm_static_cache.store_business_info(tenant_id, info)
        return info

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
        return await self._post(
            operacion="pedirPersona",
            tenant_id=tenant_id,
            payload=EntradaPedirPersona(
                resourceId=resource_id,
                resumen=resumen,
                detalle=Detalle(detalle) if detalle else None,
                pedidoCodigo=_codigo(pedido_codigo),
            ),
            response_model=SalidaPedirPersona,
            is_write=True,
            idempotency_key=derive_idempotency_key(kapso_message_id, step),
        )

    async def notify_conversation(
        self,
        *,
        tenant_id: str,
        conversacion_id: str,
        resource_id: str,
        nombre: str | None,
        estado: Literal["agente", "pide_persona", "tomada"],
        ultimo_autor: Literal["cliente", "agente", "persona", "sistema"],
        vista_previa: str,
        ultimo_en: str,
        pide_persona: bool = False,
        motivo: str | None = None,
        tomada_por: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool:
        """D9/D10: avisa resumen enmascarado al ARM (timeout 3 s, nunca bloquea ni lanza)."""
        previa = mask_pii(vista_previa or "").strip()[:120]
        payload = EntradaAvisarConversacion(
            conversacionId=str(conversacion_id)[:120],
            resourceId=resource_id[:200],
            nombre=(nombre or "").strip()[:120] or None,
            estado=estado,
            tomadaPor=(tomada_por or "").strip()[:120] or None,
            ultimoAutor=ultimo_autor,
            vistaPrevia=previa,
            ultimoEn=ultimo_en,
            pidePersona=pide_persona,
            motivo=(motivo or "").strip()[:200] or None,
        )
        key = idempotency_key or derive_idempotency_key(
            f"{conversacion_id}:{ultimo_en}:{ultimo_autor}", "avisar_conversacion"
        )
        try:
            await asyncio.wait_for(
                self._post(
                    operacion="avisarConversacion",
                    tenant_id=tenant_id,
                    payload=payload,
                    response_model=SalidaAvisarConversacion,
                    is_write=True,
                    idempotency_key=key,
                ),
                timeout=3.0,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - D10: nunca romper el turno
            logger.warning("arm_notify_conversation_failed", error=str(exc)[:200])
            return False


__all__ = [
    "ARM_UNAVAILABLE_FALLBACK_MESSAGE",
    "STATIC_CACHE_TTL_SECONDS",
    "ArmApiError",
    "ArmOrderSystem",
    "ArmStaticCache",
    "ArmUnavailableError",
    "Delivery",
    "OrderSystem",
    "arm_static_cache",
    "clear_static_cache",
    "derive_idempotency_key",
]
