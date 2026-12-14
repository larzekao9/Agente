"""Flujos de posventa por código (Fase 4): cancelar, devolver, delivery tras el pago, políticas.

Igual que `commerce_flow`: el modelo no decide nada. Cada acción exige pasos explícitos del cliente
(confirmar la cancelación, indicar producto y motivo de la devolución), el ARM aplica las reglas y
decide, y la respuesta se arma con lo que el ARM devuelve. Mayoreo, descuentos y reclamos no se
resuelven aquí: se escalan a una persona (`escalate_summary`) y el agente deja de contestar.
"""

from __future__ import annotations

import re
from typing import Any

from nova.arm.client import (
    ARM_UNAVAILABLE_FALLBACK_MESSAGE,
    ArmApiError,
    ArmUnavailableError,
    OrderSystem,
    arm_static_cache,
)
from nova.arm.schemas import Pedido
from nova.execution.business import NO_DELIVERY_REPLY, delivery_offered
from nova.execution.commerce_flow import (
    CONFIRM_RE,
    DENY_RE,
    ORDER_CODE_RE,
    CommerceOutcome,
    normalize,
    parse_quantity,
    product_tokens,
)
from nova.execution.output_verifier import extract_monetary_amounts

HUMAN_RE = re.compile(
    r"\b(mayoreo|por mayor|al por mayor|descuento|descuentito|rebaja|rebajita|"
    r"reclamo|queja|quejarme|estafa)\b"
)
CANCEL_RE = re.compile(r"\b(cancelar|cancela|cancelo|anular|anula)\b")
RETURN_RE = re.compile(r"\b(devolver|devolverlo|devolucion|devoluciones|reembolso)\b")
# «¿Cuál es su política de devoluciones?» es una duda general, no el inicio de una devolución.
SHIPPING_QUESTION_RE = re.compile(r"\b(delivery|envios?|envian|domicilio)\b")
RETURN_POLICY_RE = re.compile(
    r"\b(politicas?|condiciones|plazos?|requisitos|cuantos dias|cuanto tiempo|"
    r"como (funciona|es|son)|se puede|se pueden|aceptan|permiten)\b"
)
POLICY_RE = re.compile(
    r"\b(garantia|politica|politicas|horario|horarios|atienden|abren|cierran|formas? de pago|"
    r"metodos? de pago|aceptan|ubicacion|donde (estan|quedan)|direccion de la tienda|plazo|"
    r"hacen envios?|cambios?)\b"
    r"|\b(hacen|tienen|realizan|ofrecen|dan) (delivery|envios?|entregas?|servicio a domicilio)\b"
    r"|\b(costo|precio|cuanto (cuesta|cobran|sale|es)) (del |el |de )?(delivery|envio)\b"
)
# Tema preguntado -> palabras que la política devuelta debe contener para ser relevante.
# El buscador del ARM es léxico y a veces devuelve una política que solo comparte una
# palabra suelta ("horas", "aceptan"); sin esta guarda se contestaría con un dato ajeno.
POLICY_TOPICS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"\b(horarios?|horas?|abren|abrimos|cierran|atienden|atencion)\b"),
        re.compile(
            r"\b(horarios?|abre|abrimos|cerramos|cierra|lunes|sabados?|domingos?)\b|\d:\d\d"
        ),
    ),
    (
        re.compile(r"\b(pagos?|pagar|pagan|qr|transferencias?|tarjetas?|efectivo|deposito)\b"),
        re.compile(
            r"\b(qr|transferencias?|tarjetas?|efectivo|deposito|metodos? de pago|formas? de pago)\b"
        ),
    ),
    (
        re.compile(r"\b(ubicacion|direccion|donde)\b"),
        re.compile(r"\b(direccion|calle|avenida|esquina|ubicad[oa]s?|ubicacion)\b"),
    ),
    (
        re.compile(r"\bgarantia\b"),
        re.compile(r"\bgarantia\b"),
    ),
    (
        re.compile(r"\b(delivery|envios?|domicilio|recojo|recoger)\b"),
        re.compile(r"\b(delivery|envios?|domicilio|recojo|recoger)\b"),
    ),
)


def _relevant_policy(query: str, titulo: str, texto: str) -> bool:
    """True si la política habla de los temas por los que se preguntó (o si no hay tema claro)."""
    q = normalize(query)
    body = normalize(f"{titulo} {texto}")
    return all(req.search(body) for ask, req in POLICY_TOPICS if ask.search(q))


DELIVERY_DATA_RE = re.compile(
    r"https?://|geo:|\b[67]\d{7}\b|\b(mi direccion|mi ubicacion|mi telefono|mi cel|mi celular|"
    r"calle|avenida|av\.|barrio|urbanizacion|zona)\b"
)
SHIP_DIRECT_RE = re.compile(
    r"\b(directo|directamente|al repartidor|al conductor|yo (le )?pago|pago yo)\b"
)
SHIP_STORE_RE = re.compile(
    r"\b(con ustedes|a ustedes|por la tienda|con la tienda|junto|sumenlo|incluyanlo|les pago)\b"
)
HANDOFF_REPLY = "Te paso con una persona del equipo para ayudarte con esto."
READ_ONLY_REPLY = (
    "En este momento solo puedo responder consultas informativas "
    "(catálogo, precios, estado de pedidos, horarios y políticas). "
    "No puedo registrar pedidos, comprobantes, cancelaciones, entregas ni devoluciones ahora mismo."
)
ESTADOS_NO_CANCELABLES = {"cancelado"}
MIN_REASON_CHARS = 5
# Señales de que el mensaje ya trae el motivo de la devolución.
STATED_REASON_RE = re.compile(
    r"\b(porque|ya que|debido a|el motivo es|(llego|vino|esta|estan|salio|viene) "
    r"(rot|danad|mal|fallad|defectuos|incomplet|quebrad|rajad|oxidad)\w*|"
    r"no (funciona|sirve|prende|enciende|abre|cierra|me queda|me gusto|era)|"
    r"equivocad\w*|me equivoque)\b"
)


def stated_reason(text: str) -> str | None:
    """El mensaje completo como motivo, si ya lo explica (una pregunta no cuenta)."""
    if "?" in text or not STATED_REASON_RE.search(normalize(text)):
        return None
    return text.strip()[:400]


def _outcome(reply: str, action: str, pending: dict[str, Any] | None, **kw: Any) -> CommerceOutcome:
    return CommerceOutcome(
        handled=True, reply_text=reply, pending_action=pending, action=action, **kw
    )


async def _orders(arm: OrderSystem, tenant_id: str, resource_id: str) -> list[Pedido] | None:
    """Pedidos del cliente según el ARM, o `None` si el ARM no responde."""
    try:
        return await arm.get_customer_order(tenant_id=tenant_id, resource_id=resource_id)
    except ArmUnavailableError:
        return None
    except ArmApiError:
        return []


def _arm_down(pending: dict[str, Any] | None) -> CommerceOutcome:
    return _outcome(ARM_UNAVAILABLE_FALLBACK_MESSAGE, "arm_unavailable", pending)


def _escalate(summary: str, action: str = "escalate") -> CommerceOutcome:
    return CommerceOutcome(
        handled=True, reply_text=HANDOFF_REPLY, action=action, escalate_summary=summary
    )


async def handle_postsale_turn(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    text: str,
    pending_action: dict[str, Any] | None,
    has_pending_cart: bool,
    read_only: bool = False,
) -> CommerceOutcome:
    """Devuelve `handled=False` si el mensaje no es de posventa (lo ve el flujo de compra)."""
    t = normalize(text)
    if not t:
        return CommerceOutcome(handled=False, pending_action=pending_action)

    if pending_action:
        if read_only:
            return _outcome(READ_ONLY_REPLY, "read_only_blocked", pending_action)
        out = await _continue_pending(
            arm, tenant_id, resource_id, message_id, text, t, pending_action
        )
        if out is not None:
            return out

    if HUMAN_RE.search(t):
        return _escalate(f"El cliente pide atención de una persona: «{text.strip()[:300]}»")

    if CANCEL_RE.search(t):
        if read_only:
            return _outcome(READ_ONLY_REPLY, "read_only_blocked", pending_action)
        out = await _start_cancel(arm, tenant_id, resource_id, text, t)
        if has_pending_cart and out.action == "cancel_none":
            return _outcome(
                "No tienes pedidos activos para cancelar: lo que tienes es un carrito sin "
                "confirmar. Si no lo quieres, responde «no» y lo descarto.",
                "cancel_cart",
                None,
            )
        return out
    if RETURN_RE.search(t):
        if RETURN_POLICY_RE.search(t) and not ORDER_CODE_RE.search(t):
            return await policy_answer(arm, tenant_id, text)
        if read_only:
            return _outcome(READ_ONLY_REPLY, "read_only_blocked", pending_action)
        return await _start_return(arm, tenant_id, resource_id, message_id, text, t)

    if has_pending_cart:
        return CommerceOutcome(handled=False, pending_action=pending_action)

    if SHIP_DIRECT_RE.search(t) != SHIP_STORE_RE.search(t):
        if read_only:
            return _outcome(READ_ONLY_REPLY, "read_only_blocked", pending_action)
        out = await _shipping_choice(
            arm, tenant_id, resource_id, message_id, direct=bool(SHIP_DIRECT_RE.search(t))
        )
        if out is not None:
            return out
    if DELIVERY_DATA_RE.search(t):
        if read_only:
            return _outcome(READ_ONLY_REPLY, "read_only_blocked", pending_action)
        out = await _delivery_data(arm, tenant_id, resource_id, message_id, text)
        if out is not None:
            return out
    if POLICY_RE.search(t):
        return await policy_answer(arm, tenant_id, text)
    return CommerceOutcome(handled=False, pending_action=pending_action)


# ---------------------------------------------------------------- cancelar / devolver


def _code_in(text: str) -> str | None:
    m = ORDER_CODE_RE.search(text)
    return m.group(0).upper() if m else None


async def _start_cancel(
    arm: OrderSystem, tenant_id: str, resource_id: str, text: str, t: str
) -> CommerceOutcome:
    pedidos = await _orders(arm, tenant_id, resource_id)
    if pedidos is None:
        return _arm_down(None)
    code = _code_in(text)
    vivos = [
        p for p in pedidos if p.estado not in ESTADOS_NO_CANCELABLES and p.entrega != "entregado"
    ]
    elegido = next((p for p in vivos if p.codigo == code), None) if code else None
    if elegido is None and not code and len(vivos) == 1:
        elegido = vivos[0]
    if elegido is None:
        if not vivos:
            return _outcome(
                "No encontré pedidos activos a tu nombre para cancelar.", "cancel_none", None
            )
        lista = ", ".join(p.codigo for p in vivos[:5])
        return _outcome(
            f"¿Cuál pedido quieres cancelar? Tienes: {lista}. Escríbeme el código.",
            "cancel_ask_code",
            None,
            authorized_order_codes={p.codigo.upper() for p in vivos},
        )
    return _outcome(
        f"¿Confirmas que quieres cancelar el pedido {elegido.codigo}? Responde sí o no.",
        "cancel_confirm",
        {"type": "cancel", "codigo": elegido.codigo},
        authorized_order_codes={elegido.codigo.upper()},
    )


async def _start_return(
    arm: OrderSystem, tenant_id: str, resource_id: str, message_id: str, text: str, t: str
) -> CommerceOutcome:
    pedidos = await _orders(arm, tenant_id, resource_id)
    if pedidos is None:
        return _arm_down(None)
    pagados = [p for p in pedidos if p.estado == "pagado"]
    code = _code_in(text)
    elegido = next((p for p in pagados if p.codigo == code), None) if code else None
    if elegido is None and not code and len(pagados) == 1:
        elegido = pagados[0]
    if elegido is None:
        if not pagados:
            return _outcome(
                "No encontré pedidos pagados a tu nombre. Las devoluciones se piden sobre pedidos "
                "que ya pagaste. Si crees que es un error, te paso con una persona.",
                "return_none",
                None,
            )
        lista = ", ".join(p.codigo for p in pagados[:5])
        return _outcome(
            f"¿De cuál pedido es la devolución? Tienes: {lista}. Escríbeme el código.",
            "return_ask_code",
            None,
            authorized_order_codes={p.codigo.upper() for p in pagados},
        )
    return await _continue_return(
        arm, tenant_id, resource_id, message_id, _after_order_for_return(elegido, text)
    )


async def _continue_return(
    arm: OrderSystem,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    out: CommerceOutcome,
) -> CommerceOutcome:
    """Si ya se sabe el producto y el motivo, registra sin volver a preguntar."""
    pending = out.pending_action
    if pending and pending.get("item") and pending.get("motivo"):
        return await _register_return(
            arm, tenant_id, resource_id, message_id, pending, pending["motivo"]
        )
    return out


def _after_order_for_return(
    pedido: Pedido, text: str, motivo: str | None = None
) -> CommerceOutcome:
    items = [i for i in pedido.items if i.productoId]
    codes = {pedido.codigo.upper()}
    motivo = motivo or stated_reason(text)
    if not items:
        return _escalate(f"Devolución del pedido {pedido.codigo}: el cliente la pide.")
    tokens = product_tokens(normalize(text))
    item = None
    if len(items) == 1:
        item = items[0]
    else:
        match = [i for i in items if any(tok in normalize(i.nombre) for tok in tokens)]
        if len(match) == 1:
            item = match[0]
    if item is None:
        lista = "\n".join(f"- {i.nombre}" for i in items[:6])
        return _outcome(
            f"¿Qué producto del pedido {pedido.codigo} quieres devolver?\n{lista}",
            "return_ask_item",
            {"type": "return", "codigo": pedido.codigo, "item": None, "motivo": motivo},
            authorized_order_codes=codes,
        )
    qty = min(
        max(1, parse_quantity(normalize(text))) if re.search(r"\d", text) else int(item.cantidad),
        int(item.cantidad),
    )
    return _outcome(
        f"Entendido: devolver {qty} × {item.nombre} del pedido {pedido.codigo}. "
        "¿Cuál es el motivo de la devolución?",
        "return_ask_reason",
        {
            "type": "return",
            "codigo": pedido.codigo,
            "item": {"id": item.productoId, "nombre": item.nombre, "cantidad": qty},
            "motivo": motivo,
        },
        authorized_order_codes=codes,
    )


async def _continue_pending(
    arm: OrderSystem,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    text: str,
    t: str,
    pending: dict[str, Any],
) -> CommerceOutcome | None:
    if DENY_RE.match(t):
        return _outcome("Listo, no hice ningún cambio.", "pending_cancelled", None)

    if pending["type"] == "cancel":
        if not CONFIRM_RE.match(t):
            return _outcome(
                f"¿Confirmas que quieres cancelar el pedido {pending['codigo']}? Responde sí o no.",
                "cancel_confirm",
                pending,
                authorized_order_codes={str(pending["codigo"]).upper()},
            )
        try:
            res = await arm.cancel_order(
                tenant_id=tenant_id,
                resource_id=resource_id,
                order_code=pending["codigo"],
                kapso_message_id=message_id,
            )
        except ArmUnavailableError:
            return _arm_down(pending)
        except ArmApiError as exc:
            if exc.codigo in ("ya_pagado", "ya_despachado"):
                return _escalate(
                    f"El cliente pide cancelar el pedido {pending['codigo']} pero ya está "
                    f"{'pagado' if exc.codigo == 'ya_pagado' else 'despachado'}.",
                    "cancel_needs_human",
                )
            if exc.codigo == "ya_cancelado":
                return _outcome(
                    f"El pedido {pending['codigo']} ya estaba cancelado.", "cancel_done", None
                )
            return _outcome(f"No pude cancelar el pedido: {exc.message}", "cancel_error", None)
        extra = (
            " Tu comprobante quedó en revisión de una persona."
            if res.pagoPendienteDeRevision
            else ""
        )
        return _outcome(
            f"Cancelé el pedido {res.codigo}.{extra}",
            "cancel_done",
            None,
            authorized_order_codes={res.codigo.upper()},
        )

    if pending["type"] == "return":
        if pending.get("item") is None:
            pedidos = await _orders(arm, tenant_id, resource_id)
            if pedidos is None:
                return _arm_down(pending)
            pedido = next((p for p in pedidos if p.codigo == pending["codigo"]), None)
            if pedido is None:
                return _outcome("No encontré ese pedido a tu nombre.", "return_none", None)
            out = _after_order_for_return(pedido, text, pending.get("motivo"))
            return await _continue_return(arm, tenant_id, resource_id, message_id, out)
        if pending.get("motivo") is None:
            motivo = text.strip()
            if len(motivo) < MIN_REASON_CHARS:
                return _outcome(
                    "¿Me cuentas brevemente el motivo de la devolución?",
                    "return_ask_reason",
                    pending,
                )
            return await _register_return(arm, tenant_id, resource_id, message_id, pending, motivo)
    return None


async def _register_return(
    arm: OrderSystem,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    pending: dict[str, Any],
    motivo: str,
) -> CommerceOutcome:
    item = pending["item"]
    try:
        await arm.request_return(
            tenant_id=tenant_id,
            resource_id=resource_id,
            order_code=pending["codigo"],
            motivo=motivo[:400],
            items=[(item["id"], int(item["cantidad"]))],
            kapso_message_id=message_id,
        )
    except ArmUnavailableError:
        return _arm_down(pending)
    except ArmApiError as exc:
        if exc.codigo in ("pedido_no_elegible", "pedido_no_existe", "items_invalidos"):
            return _escalate(
                f"Devolución del pedido {pending['codigo']} no se pudo registrar "
                f"({exc.codigo}). Motivo del cliente: {motivo[:200]}",
                "return_needs_human",
            )
        return _outcome(f"No pude registrar la devolución: {exc.message}", "return_error", None)
    return _outcome(
        f"Registré tu solicitud de devolución del pedido {pending['codigo']}. "
        "Una persona del equipo la revisará y te avisará: todavía no está aprobada.",
        "return_requested",
        None,
        authorized_order_codes={str(pending["codigo"]).upper()},
    )


# ---------------------------------------------------------------- delivery tras el pago


async def _delivery_order(
    arm: OrderSystem, tenant_id: str, resource_id: str, *estados: str
) -> Pedido | None | bool:
    """Pedido con delivery en alguno de `estados`; `False` si el ARM no responde."""
    pedidos = await _orders(arm, tenant_id, resource_id)
    if pedidos is None:
        return False
    return next((p for p in pedidos if p.delivery and p.delivery.estado.value in estados), None)


async def _delivery_data(
    arm: OrderSystem, tenant_id: str, resource_id: str, message_id: str, text: str
) -> CommerceOutcome | None:
    pedido = await _delivery_order(arm, tenant_id, resource_id, "pendiente_datos")
    if pedido is False:
        return _arm_down(None)
    if not isinstance(pedido, Pedido):
        return None
    try:
        res = await arm.register_delivery_data(
            tenant_id=tenant_id,
            resource_id=resource_id,
            texto=text[:2000],
            kapso_message_id=message_id,
            pedido_codigo=pedido.codigo,
        )
    except ArmUnavailableError:
        return _arm_down(None)
    except ArmApiError:
        return None
    codes = {res.pedidoCodigo.upper()}
    if res.faltan:
        faltan = " y ".join(res.faltan)
        return _outcome(
            f"Gracias. Para coordinar el delivery del pedido {res.pedidoCodigo} "
            f"todavía me falta: {faltan}.",
            "delivery_data_partial",
            None,
            authorized_order_codes=codes,
        )
    return _outcome(
        f"Listo, ya tengo los datos de entrega del pedido {res.pedidoCodigo}. "
        "Una persona del equipo cotizará el envío y te avisaré el costo.",
        "delivery_data_done",
        None,
        authorized_order_codes=codes,
    )


async def _shipping_choice(
    arm: OrderSystem, tenant_id: str, resource_id: str, message_id: str, *, direct: bool
) -> CommerceOutcome | None:
    pedido = await _delivery_order(arm, tenant_id, resource_id, "cotizada")
    if pedido is False:
        return _arm_down(None)
    if not isinstance(pedido, Pedido):
        return None
    try:
        res = await arm.choose_shipping_payment(
            tenant_id=tenant_id,
            resource_id=resource_id,
            modalidad="directo" if direct else "tienda",
            kapso_message_id=message_id,
            pedido_codigo=pedido.codigo,
        )
    except ArmUnavailableError:
        return _arm_down(None)
    except ArmApiError:
        return None
    amounts = {float(res.montoBs)}
    codes = {res.pedidoCodigo.upper()}
    if res.modalidad.value == "directo":
        texto = (
            f"Perfecto: pagas el envío (Bs {res.montoBs:.2f}) directo al repartidor. "
            f"Una persona del equipo pedirá el delivery del pedido {res.pedidoCodigo}."
        )
    else:
        texto = (
            f"Perfecto: el envío del pedido {res.pedidoCodigo} se paga con nosotros. "
            f"Envíame el comprobante por Bs {res.montoBs:.2f}; una persona lo validará."
        )
    return _outcome(
        texto, "shipping_choice", None, authorized_amounts_bs=amounts, authorized_order_codes=codes
    )


# ---------------------------------------------------------------- políticas


_CLAUSE_TOPICS = {
    "politica": re.compile(r"\b(devolucion\w*|devolver|garantias?|cambios?)\b"),
    "envio": re.compile(r"\b(delivery|envios?)\b"),
}


def topic_clauses(text: str, topic: str) -> list[str]:
    """Las partes de la frase que preguntan por ese tema; sin ninguna, la frase entera."""
    pattern = _CLAUSE_TOPICS[topic]
    found = [c.strip() for c in re.split(r"[,;?¿.]| y | e ", text) if pattern.search(normalize(c))]
    return found or [text]


# «¿Qué políticas tienen?» (también «politcas»): pide todas, no un tema.
_ALL_POLICIES_RE = re.compile(r"\b(poli?ti?c\w*|condiciones)\b")


_NAMED_TOPIC_RE = re.compile(r"\b(devol\w*|cambi\w*|garant\w*|reembols\w*|cancel\w*|pagos?)\b")


def asks_all_policies(text: str) -> bool:
    """Pregunta por las políticas en general, sin nombrar ningún tema."""
    q = normalize(text)
    named = _NAMED_TOPIC_RE.search(q) or SHIPPING_QUESTION_RE.search(q)
    return bool(_ALL_POLICIES_RE.search(q)) and not named


async def _all_policies(arm: OrderSystem, tenant_id: str) -> CommerceOutcome:
    """Todas las políticas publicadas del negocio, resumidas a sus primeras líneas."""
    try:
        hallazgos = await arm.search_policies(tenant_id=tenant_id, query="políticas", k=5)
    except ArmUnavailableError:
        cached = arm_static_cache.get_policies(tenant_id, "políticas")
        if cached is None:
            return _arm_down(None)
        hallazgos = cached
    except ArmApiError:
        hallazgos = []
    else:
        if hallazgos:
            arm_static_cache.store_policies(tenant_id, "políticas", hallazgos)
    if not hallazgos:
        return _outcome(
            "No tengo ese dato cargado. ¿Quieres que te pase con una persona del equipo?",
            "policy_unknown",
            None,
        )
    partes: list[str] = []
    for hallazgo in hallazgos:
        cuerpo = hallazgo.texto.strip()
        if len(cuerpo) > 300:
            cuerpo = cuerpo[:300].rsplit(" ", 1)[0] + "…"
        partes.append(f"*{hallazgo.titulo}*: {cuerpo}")
    listado = "\n\n".join(partes)
    amounts = {float(a) for a in extract_monetary_amounts(listado) if _is_number(a)}
    return _outcome(
        f"Estas son nuestras políticas:\n\n{listado}",
        "policy_list",
        None,
        authorized_amounts_bs=amounts,
    )


async def policy_answer(arm: OrderSystem, tenant_id: str, text: str) -> CommerceOutcome:
    if SHIPPING_QUESTION_RE.search(normalize(text)) and not await delivery_offered(arm, tenant_id):
        return _outcome(NO_DELIVERY_REPLY, "no_delivery", None)
    if asks_all_policies(text):
        return await _all_policies(arm, tenant_id)
    try:
        hallazgos = await arm.search_policies(tenant_id=tenant_id, query=text[:300], k=2)
    except ArmUnavailableError:
        cached = arm_static_cache.get_policies(tenant_id, text[:300])
        if cached is None:
            return _arm_down(None)
        hallazgos = cached[:2]
    except ArmApiError:
        hallazgos = []
    else:
        if hallazgos:
            arm_static_cache.store_policies(tenant_id, text[:300], hallazgos)
    if not hallazgos:
        return _outcome(
            "No tengo ese dato cargado. ¿Quieres que te pase con una persona del equipo?",
            "policy_unknown",
            None,
        )
    mejor = next((h for h in hallazgos if _relevant_policy(text, h.titulo, h.texto)), None)
    if mejor is None:
        return _outcome(
            "No tengo ese dato cargado. ¿Quieres que te pase con una persona del equipo?",
            "policy_unknown",
            None,
        )
    cuerpo = mejor.texto.strip()
    if len(cuerpo) > 700:
        cuerpo = cuerpo[:700].rsplit(" ", 1)[0] + "…"
    amounts = {float(a) for a in extract_monetary_amounts(cuerpo) if _is_number(a)}
    return _outcome(
        f"{mejor.titulo}: {cuerpo}",
        "policy",
        None,
        authorized_amounts_bs=amounts,
    )


def _is_number(raw: str) -> bool:
    try:
        float(raw)
    except ValueError:
        return False
    return True
