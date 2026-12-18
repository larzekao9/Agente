"""Herramientas del agente conectadas al ARM v1 (`ArmOrderSystem`) — Fase 2.

Toda cifra monetaria y código de pedido proviene de la respuesta del ARM y se expone
como evidencia (`authorized_amounts_bs`, `authorized_order_codes`) para `output_verifier`.
Si el ARM no responde (`ArmUnavailableError`), devuelve mensaje neutro sin inventar datos.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field

from nova.arm.client import (
    ARM_UNAVAILABLE_FALLBACK_MESSAGE,
    ArmApiError,
    ArmUnavailableError,
    OrderSystem,
)
from nova.arm.schemas import DatosLeidos, Producto
from nova.security.handoff import escalate_conversation_to_human

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]


class ArmToolResult(BaseModel):
    """Resultado estandarizado de una herramienta respaldada por el ARM."""

    ok: bool
    unavailable: bool = False
    error_code: str | None = None
    reply_text: str
    data: dict[str, Any] = Field(default_factory=dict)
    authorized_amounts_bs: set[float] = Field(default_factory=set)
    authorized_order_codes: set[str] = Field(default_factory=set)


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _closest_matches(productos: list[Producto], query: str | None) -> list[Producto]:
    """El buscador del ARM es amplio: si alguno cumple TODAS las palabras, solo esos."""
    words = [w for w in _plain(query or "").split() if len(w) >= 3]
    if not words:
        return productos
    exact = [
        p
        for p in productos
        if all(w in _plain(f"{p.nombre} {p.marca} {p.categoria} {p.id}") for w in words)
    ]
    return exact or productos


async def _same_kind_within(
    arm: OrderSystem, tenant_id: str, asked: list[Producto], max_price: float
) -> list[Producto]:
    """Disponibles de la misma categoría que entran en el tope; vacío si no hay o el ARM falla."""
    kinds = {_plain(p.categoria) for p in asked if p.categoria.strip()}
    if not kinds:
        return []
    try:
        catalog = await arm.search_catalog(tenant_id=tenant_id, query=None)
    except (ArmUnavailableError, ArmApiError):
        return []
    taken = {p.id for p in asked}
    fits = [
        p
        for p in catalog
        if _plain(p.categoria) in kinds
        and p.id not in taken
        and p.stock > 0
        and p.precio_bs <= max_price
    ]
    return sorted(fits, key=lambda p: p.precio_bs, reverse=True)[:3]


async def tool_buscar_catalogo(
    arm: OrderSystem,
    *,
    tenant_id: str,
    query: str | None = None,
    offset: int = 0,
    category: str | None = None,
    max_price: float | None = None,
    keep: Callable[[Producto], bool] | None = None,
    offer_alternatives: bool = False,
) -> ArmToolResult:
    """Consulta productos activos y precios reales en el ARM."""
    try:
        productos = await arm.search_catalog(tenant_id=tenant_id, query=query)
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No pude consultar el catálogo ({exc.codigo}).",
        )

    productos = _closest_matches(productos, query)
    # Nombrar un producto entero es pedir ese, no los que comparten palabras.
    if query and (same := [p for p in productos if _plain(p.nombre) == _plain(query)]):
        productos = same
    if category:
        productos = [p for p in productos if _plain(p.categoria) == _plain(category)]
    if keep and (kept := [p for p in productos if keep(p)]):
        productos = kept
    over_budget = False
    alternatives = False
    if max_price is not None:
        if under := [p for p in productos if p.precio_bs <= max_price]:
            productos = under
        elif offer_alternatives and (
            fits := await _same_kind_within(arm, tenant_id, productos, max_price)
        ):
            # Agente #11: «Mi límite es 500» tras un producto caro o agotado pide una
            # alternativa disponible del mismo tipo, no repetir el que no alcanza.
            productos, alternatives = fits, True
        else:
            over_budget = bool(productos)
            productos = sorted(productos, key=lambda p: p.precio_bs)[:3]
    if not productos:
        return ArmToolResult(
            ok=True,
            reply_text="No encontré productos activos que coincidan con tu búsqueda.",
            data={"productos": []},
        )

    amounts = {float(p.precio_bs) for p in productos}
    # Con pocos resultados se muestra la descripción del ARM: es la única fuente de características.
    detallar = len(productos) <= 3
    lineas = []
    # Una categoría se muestra entera: «más» recorre el catálogo, no la categoría.
    page = productos if category else productos[offset : offset + 10]
    for number, p in enumerate(page, start=offset + 1):
        bullet = f"{number}." if len(page) > 1 else "-"
        linea = f"{bullet} {p.nombre} ({p.id}): Bs {p.precio_bs:.2f}"
        if p.stock <= 0:
            linea += " — agotado"
        if detallar and p.descripcion.strip():
            linea += f"\n  {p.descripcion.strip()}"
        lineas.append(linea)
    nota = ""
    if len(productos) > len(page):
        last = offset + len(page)
        more = " Escribe «más» para ver el resto" if last < len(productos) else " No hay más"
        nota = (
            f"\n(Te muestro {len(page)} de {len(productos)}: del {offset + 1} al {last}."
            f"{more}, o dime qué buscas.)"
        )
    header = "Productos disponibles:"
    if max_price is not None:
        amounts.add(max_price)
    if alternatives:
        header = f"Eso no entra en Bs {max_price:.0f}. Dentro de ese tope tengo:"
    elif over_budget:
        header = f"No tengo nada de eso hasta Bs {max_price:.0f}. Lo más económico es:"
    return ArmToolResult(
        ok=True,
        reply_text=f"{header}\n" + "\n".join(lineas) + nota,
        data={"productos": [p.model_dump(mode="json") for p in productos]},
        authorized_amounts_bs=amounts,
    )


async def tool_cotizar_carrito(
    arm: OrderSystem,
    *,
    tenant_id: str,
    items: list[tuple[str, int]],
    delivery_type: Literal["recojo", "delivery"],
) -> ArmToolResult:
    """Cotiza el carrito en el ARM (en delivery, el envío se cotiza después del pago)."""
    try:
        res = await arm.quote_cart(tenant_id=tenant_id, items=items, delivery_type=delivery_type)
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No pude cotizar el carrito: {exc.message}",
        )

    cot = res.root
    amounts = {float(cot.subtotal_bs), float(cot.total_bs)}
    if cot.envio_bs is not None:
        amounts.add(float(cot.envio_bs))

    if cot.envioPorCotizar:
        texto = (
            f"Subtotal de productos: Bs {cot.subtotal_bs:.2f}. "
            "El costo de delivery se cotiza después de confirmar el pago del pedido."
        )
    else:
        texto = f"Total para recojo en tienda: Bs {cot.total_bs:.2f}."

    return ArmToolResult(
        ok=True,
        reply_text=texto,
        data=cot.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
    )


async def tool_crear_pedido(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    items: list[tuple[str, int]],
    delivery_type: Literal["recojo", "delivery"],
    kapso_message_id: str,
    direccion: str | None = None,
) -> ArmToolResult:
    """Crea un pedido en el ARM con precios y reserva de stock calculados por el ARM."""
    try:
        ped = await arm.create_order(
            tenant_id=tenant_id,
            resource_id=resource_id,
            items=items,
            delivery_type=delivery_type,
            kapso_message_id=kapso_message_id,
            direccion=direccion,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No se pudo crear el pedido: {exc.message}",
        )

    amounts = {float(ped.subtotal_bs), float(ped.envio_bs), float(ped.total_bs)}
    for item in ped.items:
        amounts.add(float(item.precio_unitario_bs))
        amounts.add(float(item.subtotal_bs))

    nota_envio = (
        " El envío por delivery se cotiza después de confirmar el pago."
        if ped.envioPorCotizar
        else ""
    )
    return ArmToolResult(
        ok=True,
        reply_text=(
            f"Pedido {ped.codigo} creado por Bs {ped.total_bs:.2f}.{nota_envio} "
            "Queda pendiente de pago: envía tu comprobante para que una persona lo valide."
        ),
        data=ped.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
        authorized_order_codes={ped.codigo.upper()},
    )


def _quote_amounts(
    lineas: list[Any], subtotal: float, envio: float | None, total: float
) -> set[float]:
    amounts = {float(subtotal), float(total)}
    if envio is not None:
        amounts.add(float(envio))
    for ln in lineas:
        amounts.add(float(ln.precio_unitario_bs))
        amounts.add(float(ln.subtotal_bs))
    return amounts


async def tool_emitir_cotizacion(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    items: list[tuple[str, int]],
    delivery_type: Literal["recojo", "delivery"],
    kapso_message_id: str,
    step: str = "emitir_cotizacion",
) -> ArmToolResult:
    """ARM #5: guarda la cotización que el cliente acepta. Precios y totales los fija el ARM."""
    try:
        cot = await arm.emit_quote(
            tenant_id=tenant_id,
            resource_id=resource_id,
            items=items,
            delivery_type=delivery_type,
            kapso_message_id=kapso_message_id,
            step=step,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No pude cotizar el carrito: {exc.message}",
            data={"detalles": exc.detalles},
        )
    return ArmToolResult(
        ok=True,
        reply_text="",
        data=cot.model_dump(mode="json"),
        authorized_amounts_bs=_quote_amounts(
            cot.lineas, cot.subtotal_bs, cot.envio_bs, cot.total_bs
        ),
    )


async def tool_confirmar_cotizacion(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    quote_id: str,
    version: int,
    kapso_message_id: str,
    direccion: str | None = None,
) -> ArmToolResult:
    """ARM #5: crea el pedido solo desde la cotización aceptada; el ARM revalida bajo bloqueo."""
    try:
        ped = await arm.confirm_quote(
            tenant_id=tenant_id,
            resource_id=resource_id,
            quote_id=quote_id,
            version=version,
            kapso_message_id=kapso_message_id,
            direccion=direccion,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No se pudo crear el pedido: {exc.message}",
            data={"detalles": exc.detalles},
        )

    amounts = {float(ped.subtotal_bs), float(ped.envio_bs), float(ped.total_bs)}
    for item in ped.items:
        amounts.add(float(item.precio_unitario_bs))
        amounts.add(float(item.subtotal_bs))
    nota_envio = (
        " El envío por delivery se cotiza después de confirmar el pago."
        if ped.envioPorCotizar or str(ped.tipoEntrega) == "delivery"
        else ""
    )
    return ArmToolResult(
        ok=True,
        reply_text=(
            f"Pedido {ped.codigo} creado por Bs {ped.total_bs:.2f}.{nota_envio} "
            "Queda pendiente de pago: envía tu comprobante para que una persona lo valide."
        ),
        data=ped.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
        authorized_order_codes={ped.codigo.upper()},
    )


async def tool_consultar_pedido(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    order_code: str | None = None,
) -> ArmToolResult:
    """Consulta el estado real de los pedidos de este cliente en el ARM."""
    try:
        pedidos = await arm.get_customer_order(
            tenant_id=tenant_id,
            resource_id=resource_id,
            order_code=order_code,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        if exc.codigo == "pedido_no_existe":
            return ArmToolResult(
                ok=False,
                error_code=exc.codigo,
                reply_text="No encontré ese pedido registrado a tu nombre.",
            )
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=f"No pude consultar el pedido: {exc.message}",
        )

    if not pedidos:
        return ArmToolResult(
            ok=True,
            reply_text="No encontré pedidos registrados a tu nombre.",
            data={"pedidos": []},
        )

    amounts = {float(p.total_bs) for p in pedidos}
    codes = {p.codigo.upper() for p in pedidos}
    lineas = [f"- {p.codigo} (Bs {p.total_bs:.2f}): {p.situacion}" for p in pedidos]
    return ArmToolResult(
        ok=True,
        reply_text="Estado de tus pedidos:\n" + "\n".join(lineas),
        data={"pedidos": [p.model_dump(mode="json") for p in pedidos]},
        authorized_amounts_bs=amounts,
        authorized_order_codes=codes,
    )


def _format_ambiguous_receipt_reply(candidatos: list[dict[str, Any]]) -> str:
    if not candidatos:
        return (
            "Tienes más de un pago pendiente y no quiero asociar tu comprobante al equivocado. "
            "Indícame el código del pedido (y si es para el envío) para registrarlo."
        )
    lineas: list[str] = []
    for item in candidatos:
        code = str(item.get("pedidoCodigo") or "").strip().upper()
        concepto = str(item.get("concepto") or "pedido").strip().lower()
        monto_raw = item.get("montoBs")
        monto_txt = f" (Bs {float(monto_raw):.2f})" if isinstance(monto_raw, (int, float)) else ""
        if concepto == "envio":
            lineas.append(f"- Envío del pedido {code}{monto_txt}")
        else:
            lineas.append(f"- Pedido {code}{monto_txt}")
    return (
        "Tienes más de un pago pendiente y no quiero asociar tu comprobante al equivocado. "
        "¿A cuál corresponde?\n"
        + "\n".join(lineas)
        + "\nIndícame el código del pedido (y si es para el envío) para registrarlo."
    )


async def tool_registrar_comprobante(
    arm: OrderSystem | None,
    *,
    tenant_id: str,
    resource_id: str,
    image_bytes: bytes,
    kapso_message_id: str,
    datos_leidos: DatosLeidos | dict[str, Any] | None = None,
    order_code: str | None = None,
    concept: Literal["pedido", "envio"] | None = None,
) -> ArmToolResult:
    """Registra un comprobante en el ARM en estado `por_validar` (nunca marca pagado)."""
    if arm is None or not callable(getattr(arm, "register_receipt", None)):
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="receipt_not_supported",
            reply_text=(
                "En este momento no tengo habilitado el registro de comprobantes. "
                "Si deseas, puedo pasarte con una persona del equipo."
            ),
        )
    datos_model = (
        DatosLeidos.model_validate(datos_leidos)
        if isinstance(datos_leidos, dict)
        else datos_leidos
    )
    extra_kwargs: dict[str, Any] = {}
    if order_code is not None:
        extra_kwargs["order_code"] = order_code
    if concept is not None:
        extra_kwargs["concept"] = concept
    try:
        comp = await arm.register_receipt(
            tenant_id=tenant_id,
            resource_id=resource_id,
            image_bytes=image_bytes,
            kapso_message_id=kapso_message_id,
            datos_leidos=datos_model,
            **extra_kwargs,
        )
    except ArmUnavailableError:
        return ArmToolResult(
            ok=False,
            unavailable=True,
            error_code="arm_unavailable",
            reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE,
        )
    except ArmApiError as exc:
        if exc.codigo == "comprobante_ambiguo":
            raw_cands = exc.detalles.get("candidatos")
            candidatos = (
                [c for c in raw_cands if isinstance(c, dict)]
                if isinstance(raw_cands, list)
                else []
            )
            cand_codes = {
                str(c.get("pedidoCodigo")).strip().upper()
                for c in candidatos
                if c.get("pedidoCodigo")
            }
            cand_amounts = {
                float(c["montoBs"])
                for c in candidatos
                if isinstance(c.get("montoBs"), (int, float))
            }
            return ArmToolResult(
                ok=False,
                error_code=exc.codigo,
                reply_text=_format_ambiguous_receipt_reply(candidatos),
                data={"candidatos": candidatos},
                authorized_amounts_bs=cand_amounts,
                authorized_order_codes=cand_codes,
            )
        mensajes = {
            "sin_pedido_por_pagar": (
                "No encontré un pedido pendiente de pago a tu nombre. "
                "Si deseas hacer un pedido nuevo, dime qué producto buscas."
            ),
            "demasiados_comprobantes": (
                "Ya recibimos el máximo de comprobantes para este pedido y están en revisión. "
                "Si necesitas ayuda, dime y te paso con una persona del equipo."
            ),
            "imagen_invalida": (
                "No pude procesar esa imagen como comprobante (formato o tamaño no válido). "
                "Por favor envía una captura clara en JPG o PNG."
            ),
        }
        return ArmToolResult(
            ok=False,
            error_code=exc.codigo,
            reply_text=mensajes.get(
                exc.codigo, f"No se pudo registrar el comprobante: {exc.message}"
            ),
        )

    amounts = {float(comp.totalBs)}
    if comp.montoLeidoBs is not None:
        amounts.add(float(comp.montoLeidoBs))
    concepto_txt = (
        f"el envío del pedido {comp.pedidoCodigo}"
        if comp.concepto.value == "envio"
        else f"el pedido {comp.pedidoCodigo}"
    )
    return ArmToolResult(
        ok=True,
        reply_text=(
            f"Recibimos tu comprobante para {concepto_txt} (Bs {comp.totalBs:.2f}). "
            "Queda por validar: una persona del equipo lo revisará y te confirmará."
        ),
        data=comp.model_dump(mode="json"),
        authorized_amounts_bs=amounts,
        authorized_order_codes={comp.pedidoCodigo.upper()},
    )


async def tool_escalar_a_humano(
    conn: AsyncConn,
    arm: OrderSystem,
    *,
    tenant_id: str,
    conversation_id: int,
    customer_id: int,
    resource_id: str,
    reason: str,
    summary: str,
    kapso_message_id: str,
    detalle: str | None = None,
    pedido_codigo: str | None = None,
) -> ArmToolResult:
    """Silencia al agente en su propia BD y notifica una tarea `atencion_cliente` al ARM."""
    await escalate_conversation_to_human(
        conn,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        customer_id=customer_id,
        reason=reason,
        active_order_code=pedido_codigo,
    )

    tarea_id: int | None = None
    try:
        res = await arm.request_human(
            tenant_id=tenant_id,
            resource_id=resource_id,
            resumen=summary,
            kapso_message_id=kapso_message_id,
            detalle=detalle,
            pedido_codigo=pedido_codigo,
        )
        tarea_id = res.tareaId
    except (ArmUnavailableError, ArmApiError):
        # El silencio en la BD del agente ya quedó garantizado aunque el ARM esté caído.
        tarea_id = None

    return ArmToolResult(
        ok=True,
        reply_text="Te paso con una persona del equipo para ayudarte con esto.",
        data={"silenced": True, "arm_tarea_id": tarea_id},
    )
