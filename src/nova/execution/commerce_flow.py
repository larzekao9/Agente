"""Flujo comercial por código (Fase 2): buscar → cotizar → crear pedido → consultar estado.

El modelo NO decide pedidos, precios ni totales (reglas 2 y 3 del proyecto). Este módulo lee lo
que el cliente ESCRIBIÓ, consulta al ARM y redacta la respuesta con plantillas: toda cifra y todo
código salen de la respuesta del ARM. Lo que no reconoce queda para el especialista (modelo).

El carrito pendiente vive en el estado del hilo (`pending_cart`): líneas y tipo de entrega, nada
más. Para crear el pedido hacen falta DOS pasos explícitos del cliente (elegir recojo/delivery y
confirmar); la clave de idempotencia se deriva del ID del mensaje de Kapso, no del modelo.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal

from nova.arm.client import ARM_UNAVAILABLE_FALLBACK_MESSAGE, OrderSystem
from nova.arm.schemas import Producto
from nova.commerce.facts import now
from nova.execution.arm_tools import (
    ArmToolResult,
    tool_buscar_catalogo,
    tool_confirmar_cotizacion,
    tool_consultar_pedido,
    tool_cotizar_carrito,
    tool_crear_pedido,
    tool_emitir_cotizacion,
)
from nova.execution.business import NO_DELIVERY_REPLY, delivery_offered

Entrega = Literal["recojo", "delivery"]

PURCHASE_RE = re.compile(
    r"\b(quiero|quisiera|necesito|dame|deme|me llevo|pido|pedir|compro|comprar|ponme|agrega|anota|"
    r"me das|llevar|llevo)\b"
)
QTY_LEAD_RE = re.compile(
    r"^\s*(?:\d+|un|uno|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|docena)\s+[a-z]{3,}"
)
CATALOG_RE = re.compile(
    r"\b(precio|precios|cuanto cuestan?|cuanto salen?|cuanto valen?|cuestan?|"
    r"tienen|tiene|tienes|tenes|hay|venden|vendes|"
    r"disponible|disponibles|catalogo)\b"
    r"|\b(todos los|lista de|listado de|que|cuales) (productos|articulos)\b"
)
STATUS_RE = re.compile(
    r"\bp-\d{3,6}\b|\b(estado de mi (pedido|orden|compra)|como va mi (pedido|orden|compra)|"
    r"donde esta mi (pedido|orden|compra|paquete)|mi pedido)\b"
)
# Aún sin flujo por código (Fase 4): lo ve el especialista y, si hace falta, una persona.
SKIP_RE = re.compile(
    r"\b(cancelar|cancela|anular|anula|devolver|devolucion|reembolso|reclamo|queja)\b"
)
CONFIRM_RE = re.compile(
    r"^\s*(si|sip|confirmo|confirmado|dale|ok|okay|listo|de acuerdo|va|claro|correcto|adelante|"
    r"si confirmo|si, confirmo)\b"
)
# Solo una negativa clara descarta el pedido: «no está bien» pide un cambio, no cancelar.
DENY_RE = re.compile(
    r"^\s*(?:(?:no|nop)(?:[\s,]+gracias)?[\s.!]*$|"
    r"(?:no[\s,]+)?(?:quiero cancelar|no quiero|no confirmo|no lo quiero|cancela|cancelar|"
    r"cancelalo|mejor no|olvidalo|olvida)\b)"
)
CHANGE_RE = re.compile(
    r"^\s*no[\s,]+(esta bien|es eso|es asi|era eso|es correcto|esta correcto)\b|\besta mal\b"
)
# ARM #5: un «sí» con condición no es aceptación («si me lo dejas en 300», «ok pero más barato»).
CONDITIONAL_RE = re.compile(
    r"\b(pero|siempre que|siempre y cuando|solo si|con tal|aunque|excepto|a menos|"
    r"mas barato|descuento|rebaja)\b|"
    r"^\s*si\s+(me|lo|la|le|es|esta|hay|puedes|podes|pueden|bajas|dejas|haces|rebajas)\b"
)
RECOJO_RE = re.compile(
    r"\b(recojo|recoger|recojer|recogerlo|retiro|retirar|retirarlo|en tienda|paso por|paso a)\b"
)
DELIVERY_RE = re.compile(
    r"\b(delivery|envio|enviar|enviarlo|domicilio|a mi casa|mandar|mandalo|mandenlo)\b"
)
# Respuestas enteras, sin nada más: si traen otra cosa, las lee el modelo.
DELIVERY_ANSWER_RE = re.compile(
    r"(?:(?:lo |la |los )?(?:recojo|paso a recoger)(?: en (?:la )?tienda)?"
    r"|(?:para |por |con |quiero )?delivery(?: por favor)?|envio a domicilio)"
)
YES_ANSWER_RE = re.compile(r"(?:si|dale|ok)?[ ,]*(?:confirmo|confirmado)?(?: por favor)?")
ORDER_CODE_RE = re.compile(r"\bP-\d{3,6}\b", re.IGNORECASE)

NUMBER_WORDS = {
    "un": 1,
    "uno": 1,
    "una": 1,
    "dos": 2,
    "tres": 3,
    "cuatro": 4,
    "cinco": 5,
    "seis": 6,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
    "diez": 10,
    "docena": 12,
}
STOPWORDS = {
    "quiero",
    "quisiera",
    "necesito",
    "dame",
    "deme",
    "me",
    "llevo",
    "pido",
    "pedir",
    "compro",
    "comprar",
    "ponme",
    "agrega",
    "anota",
    "das",
    "llevar",
    "el",
    "la",
    "los",
    "las",
    "un",
    "una",
    "uno",
    "unos",
    "unas",
    "de",
    "del",
    "al",
    "a",
    "y",
    "e",
    "o",
    "para",
    "por",
    "con",
    "en",
    "que",
    "cuanto",
    "cuesta",
    "sale",
    "vale",
    "precio",
    "precios",
    "tienen",
    "tiene",
    "hay",
    "venden",
    "disponible",
    "disponibles",
    "catalogo",
    "favor",
    "porfavor",
    "hola",
    "buenas",
    "buenos",
    "dias",
    "tardes",
    "noches",
    "gracias",
    "tambien",
    "ademas",
    "mas",
    "solo",
    "nomas",
    "algun",
    "alguna",
    "algo",
    "su",
    "tu",
    "mi",
    "unidad",
    "unidades",
    "pieza",
    "piezas",
    "x",
    "si",
    "no",
    "es",
    "son",
    "estan",
    "esta",
    "como",
    "cual",
    "cuales",
    # Palabras genéricas de «¿qué más tienen?»: no son el nombre de un producto.
    "producto",
    "productos",
    "articulo",
    "articulos",
    "todo",
    "todos",
    "toda",
    "todas",
    "ese",
    "esa",
    "eso",
    "este",
    "esto",
    "lista",
    "listado",
    "ofrecen",
    "manejan",
    "muestrame",
    "mostrar",
    "tienes",
    "tenes",
    "vendes",
    "ofreces",
    "manejas",
    "muestra",
    "ver",
    "ustedes",
    "tienda",
    "pagar",
}
TOTAL_QUESTION_RE = re.compile(r"\b(total|cuanto (es|seria|sale|va|queda|debo))\b")
SEGMENT_SPLIT_RE = re.compile(r",|;|\by\b|\be\b|\btambien\b|\bademas\b|\bmas\b")


_ASKS_ABOUT_DELIVERY_RE = re.compile(r"\?|\b(hacen|tienen|hay|cuanto|cuesta)\b")


def stated_delivery(said: list[str]) -> Literal["recojo", "delivery"] | None:
    """Cómo dijo el cliente que lo recibe; vale lo último que afirmó, no lo que preguntó."""
    for message in reversed(said[-6:]):
        text = normalize(message)
        delivery, recojo = bool(DELIVERY_RE.search(text)), bool(RECOJO_RE.search(text))
        if delivery != recojo and not _ASKS_ABOUT_DELIVERY_RE.search(text):
            return "delivery" if delivery else "recojo"
    return None


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    sin_tildes = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", sin_tildes).strip()


# «ya pagué, confírmame» avisa de un pago: no es el sí que crea el pedido.
_PAID_CLAIM_RE = re.compile(
    r"\b(pague|pagado|transferi|deposite|acabo de pagar|"
    r"hice (el|la) (pago|deposito|transferencia))\b"
)
NOT_CREATED_YET = (
    "Todavía no creé tu pedido, así que aún no hay nada que pagar. "
    "¿Confirmas el pedido? Responde sí o no."
)


def claims_payment(text: str) -> bool:
    t = normalize(text)
    return bool(_PAID_CLAIM_RE.search(t)) and not re.search(r"\bno (he )?(pague|pagado)\b", t)


# «máximo 300», «hasta 80 bs», «tengo 50 bs»: un tope de precio, no una medida.
_BUDGET_RE = re.compile(
    r"\b(?:(?:maximo|max|hasta|menos de|no mas de|por debajo de|presupuesto(?: es)?(?: de)?|"
    r"limite(?: es)?(?: de)?)"
    r"\s*(?:de\s+)?(?:bs\.?\s*)?(\d{2,6})(?:\s*(?:bs\b|bolivianos))?"
    r"(?![\d.,/]|\s*(?:\"|pulg|mm\b|cm\b|m\b|w\b|unid))"
    r"|(?:tengo|con)\s+(\d{2,6})\s*(?:bs\b|bolivianos))"
)


def conditional_confirm_outcome(pending_cart: dict[str, Any] | None) -> CommerceOutcome:
    """ARM #5: un «sí, pero…» no crea el pedido; se pide una confirmación sin condiciones."""
    return CommerceOutcome(
        handled=True,
        reply_text=(
            "Para registrar el pedido necesito tu confirmación sin condiciones. "
            "Si quieres cambiar algo, dime qué; si estás de acuerdo con los montos, "
            "responde «sí»."
        ),
        pending_cart=pending_cart,
        action="conditional_confirm",
    )


def price_limit(text: str) -> float | None:
    found = _BUDGET_RE.search(normalize(text))
    return float(found.group(1) or found.group(2)) if found else None


def build_resource_id(
    *, phone_number: str | None, business_scoped_user_id: str | None = None
) -> str:
    """Identificador del cliente ante el ARM: su teléfono (llave natural entre sistemas, D6)."""
    if phone_number:
        digitos = re.sub(r"\D", "", phone_number)
        if digitos:
            return f"wa:+{digitos}"
    if business_scoped_user_id:
        return f"bsuid:{business_scoped_user_id}"
    raise ValueError("Se necesita teléfono o BSUID para identificar al cliente ante el ARM")


@dataclass
class CommerceOutcome:
    handled: bool
    reply_text: str = ""
    pending_cart: dict[str, Any] | None = None
    pending_action: dict[str, Any] | None = None
    escalate_summary: str | None = None
    authorized_amounts_bs: set[float] = field(default_factory=set)
    authorized_order_codes: set[str] = field(default_factory=set)
    preserve_pii_tokens: set[str] = field(default_factory=set)
    outbound_image: dict[str, str] | None = None
    action: str = ""
    # Productos que se le mostraron al cliente: sirven para entender «ese», «el más barato»…
    products: list[dict[str, Any]] = field(default_factory=list)


def _money(x: float) -> str:
    return f"Bs {x:,.2f}".replace(",", " ") if x >= 10000 else f"Bs {x:.2f}"


def parse_quantity(segment: str) -> int:
    for token in segment.split():
        if token.isdigit():
            n = int(token)
            if 0 < n <= 999:
                return n
        if token in NUMBER_WORDS:
            return NUMBER_WORDS[token]
    return 1


def product_tokens(segment: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", segment)
    return [
        t
        for t in tokens
        if t not in STOPWORDS and not t.isdigit() and t not in NUMBER_WORDS and len(t) >= 3
    ]


MEASURE_RE = re.compile(r'(\d+(?:[.,/]\d+)?)\s*("|”|pulg\w*|mm\b|cm\b|w\b|oz\b|l\b|kg\b|hp\b)')


def measures(text_norm: str) -> set[str]:
    """Medidas escritas (3", 650W, 1 L); una cantidad suelta no cuenta."""
    return {
        f"{number}{'"' if unit.startswith(('pulg', '”')) else unit}"
        for number, unit in MEASURE_RE.findall(text_norm)
    }


def said_number(text_norm: str) -> str | None:
    """«la de 4»: el número que distingue, aunque el cliente no diga la unidad."""
    found = re.search(r"\bde (\d+)\b", text_norm)
    return found.group(1) if found else None


def _has_number(name: str, number: str) -> bool:
    return bool(re.search(rf"(?<!\d){number}(?!\d)", normalize(name)))


_SUPERLATIVES = (
    (r"\b(mas grande|la grande|el grande)\b", "size", max),
    (r"\b(mas (chic|pequen)\w*|la chica|el chico)\b", "size", min),
    (r"\b(mas (barat|economic)\w*)", "price", min),
    (r"\b(mas car[oa])\b", "price", max),
)


def _by_superlative(text_norm: str, opciones: list[dict[str, Any]]) -> dict[str, Any] | None:
    """«la más grande», «el más barato»: solo si señala a una sola opción."""
    for pattern, kind, pick in _SUPERLATIVES:
        if not re.search(pattern, text_norm):
            continue
        values: list[float] = []
        for opt in opciones:
            if kind == "price":
                values.append(float(opt["precio_bs"]))
            elif found := re.search(r"\d+", str(opt["nombre"])):
                values.append(float(found.group()))
        if len(values) != len(opciones):
            return None
        best = pick(values)
        return opciones[values.index(best)] if values.count(best) == 1 else None
    return None


def _haystack(p: Producto) -> str:
    return normalize(f"{p.nombre} {p.marca} {p.categoria} {p.id}")


def _singular(token: str) -> str:
    return token[:-1] if len(token) > 4 and token.endswith("s") else token


def pick_product(
    tokens: list[str], candidates: list[Producto]
) -> tuple[Producto | None, list[Producto]]:
    """Devuelve (producto elegido, opciones). Elige solo si coincide UNO de forma clara."""
    if not candidates:
        return None, []
    singles = [_singular(t) for t in tokens]
    exactos = [p for p in candidates if all(s in _haystack(p) for s in singles)]
    if len(exactos) == 1:
        return exactos[0], []
    if len(exactos) > 1:
        return None, exactos[:3]
    if len(candidates) == 1:
        return candidates[0], []
    return None, candidates[:3]


def _arm_down(res: ArmToolResult) -> CommerceOutcome | None:
    if res.unavailable:
        return CommerceOutcome(
            handled=True, reply_text=ARM_UNAVAILABLE_FALLBACK_MESSAGE, action="arm_unavailable"
        )
    return None


def _product_ref(p: Producto) -> dict[str, Any]:
    """Lo que se recuerda de un producto mostrado, con su momento de lectura (Agente #11)."""
    return {
        "id": p.id,
        "nombre": p.nombre,
        "precio_bs": float(p.precio_bs),
        "stock": p.stock,
        "categoria": p.categoria,
        "descripcion": p.descripcion,
        "atributos": dict(p.atributos),
        "precio_mayoreo_desde_unidades": p.precio_mayoreo_desde_unidades,
        "_fetched_at": now().isoformat(),
    }


def _stock_problem(
    product: dict[str, Any],
    cantidad: int,
    lineas: list[dict[str, Any]],
    entrega: Entrega | None,
) -> CommerceOutcome | None:
    """No se arma un pedido con lo que no hay: se avisa y se conserva lo ya elegido."""
    stock = float(product.get("stock", cantidad))
    if stock >= cantidad:
        return None
    nombre = product["nombre"]
    if stock <= 0:
        texto = f"«{nombre}» está agotado por ahora, así que no lo agregué."
    else:
        texto = f"De «{nombre}» solo quedan {int(stock)}. ¿Cuántos quieres?"
    return CommerceOutcome(
        handled=True,
        reply_text=texto,
        pending_cart={"lineas": lineas, "entrega": entrega} if lineas else None,
        action="out_of_stock",
    )


def cart_view(
    cart: dict[str, Any] | None,
    interest: list[dict[str, Any]] | None = None,
    seen: list[dict[str, Any]] | None = None,
) -> CommerceOutcome:
    """Muestra el carrito sin confirmar (aún no es un pedido en el ARM)."""
    if not (cart or {}).get("lineas") and not (cart or {}).get("disambiguation") and interest:
        # Lo que descartó o no confirmó no se pierde: vuelve al carrito, sin pedir nada todavía.
        cart = {"lineas": [dict(ln) for ln in interest], "entrega": None}
    lineas = (cart or {}).get("lineas") or []
    disamb = (cart or {}).get("disambiguation")
    if not lineas:
        if cart and isinstance(disamb, dict):
            return disambiguation_reply(cart, disamb, prefix="Todavía falta elegir un producto.")
        if seen:
            vistos = "\n".join(f"- {p['nombre']}: {_money(p['precio_bs'])}" for p in seen[:4])
            return CommerceOutcome(
                handled=True,
                reply_text=f"Estábamos viendo:\n{vistos}\n¿Te interesa alguno?",
                pending_cart=cart,
                authorized_amounts_bs={float(p["precio_bs"]) for p in seen[:4]},
                action="cart_view",
            )
        return CommerceOutcome(
            handled=True,
            reply_text="Tu carrito está vacío. Dime qué producto quieres y lo armo.",
            pending_cart=cart,
            action="cart_view",
        )
    assert cart is not None
    total = sum(float(ln["precio_bs"]) * int(ln["cantidad"]) for ln in lineas)
    if isinstance(disamb, dict):
        ask = disambiguation_reply(
            cart,
            disamb,
            prefix=f"Tu carrito (sin confirmar):\n{_cart_summary(cart)}\nFalta elegir:",
        )
        ask.authorized_amounts_bs |= {total} | {float(ln["precio_bs"]) for ln in lineas}
        ask.action = "cart_view"
        return ask
    entrega = cart.get("entrega")
    paso = (
        "¿Confirmas el pedido? Responde sí o no."
        if entrega
        else "¿Lo recoges en tienda o prefieres delivery?"
    )
    detalle = {"recojo": "Entrega: recojo en tienda.\n", "delivery": "Entrega: delivery.\n"}
    return CommerceOutcome(
        handled=True,
        reply_text=(
            f"Tu carrito (todavía sin confirmar):\n{_cart_summary(cart)}\n"
            f"Subtotal de productos: {_money(total)}.\n{detalle.get(str(entrega), '')}{paso}"
        ),
        pending_cart=cart,
        authorized_amounts_bs={total} | {float(ln["precio_bs"]) for ln in lineas},
        action="cart_view",
    )


_REFERENCE_RE = re.compile(
    r"\b(ese|esa|eso|esos|esas|este|esta|el modelo|el mas (barato|economico|caro))\b"
)


PICK_RE = re.compile(r"^\s*(?:(?:quiero|dame)\s+)?(?:el|la)\s+de\s+\d+\s*[a-z\"]{0,3}[\s.!]*$")
# Para recomendar o comparar precios hay que ver todos los del mismo tipo.
RECOMMEND_RE = re.compile(r"\b(recomi?end\w*|conviene|cual es mejor|mas (barato|economico|caro))\b")


def remember_products(
    shown: list[dict[str, Any]], previous: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Lo último mostrado primero, sin olvidar lo visto antes (p. ej. el otro modelo)."""
    ids = {p["id"] for p in shown}
    return [*shown, *[p for p in previous if p["id"] not in ids]][:12]


_FILLER_RE = re.compile(r"^(recom|cual|convien|caracter|barat|econom|car[oa]|mejor|precio|modelo)")


def same_kind_query(query: str, last_products: list[dict[str, Any]]) -> str:
    """Para recomendar se miran todos los del mismo tipo, no solo el que supuso el modelo."""
    words = [w for w in product_tokens(normalize(query)) if not _FILLER_RE.match(w)]
    # Manda la palabra que nombra un producto visto; sin producto, se sigue con lo último visto.
    names = " ".join(normalize(str(p["nombre"])) for p in last_products)
    known = [w for w in words if w.rstrip("s") in names]
    if known or words:
        return (known or words)[0]
    seen = product_tokens(normalize(last_products[0]["nombre"])) if last_products else []
    return seen[0] if seen else query


def reference_outcome(
    text: str,
    model_items: list[tuple[str, int]],
    last_products: list[dict[str, Any]],
    cart: dict[str, Any] | None,
    *,
    last_focused_id: str | None = None,
) -> tuple[dict[str, Any] | None, CommerceOutcome | None]:
    """Resuelve «ese», «la primera», «la otra», «dame 2»…: (producto, None) o (None, pregunta).

    Lo decide el código con las palabras del cliente; lo que supuso el modelo no basta.
    """
    from nova.execution.rescate import resolve_product_reference

    t = normalize(text)
    if not last_products:
        return None, None
    cantidad = model_items[0][1] if model_items else (parse_quantity(t) or 1)

    resolved, is_ambiguous = resolve_product_reference(
        text, last_products, last_focused_id=last_focused_id
    )
    if resolved is not None:
        return resolved, None
    if is_ambiguous:
        disamb = {"query": "ese producto", "cantidad": cantidad, "opciones": last_products[:6]}
        state = {
            "lineas": list((cart or {}).get("lineas") or []),
            "entrega": (cart or {}).get("entrega"),
            "disambiguation": disamb,
            "pending_segments": [],
        }
        return None, disambiguation_reply(state, disamb)

    if not (_REFERENCE_RE.search(t) or PICK_RE.match(t)):
        return None, None
    # «el de 800»: si la medida señala un solo producto visto, es ese.
    if (measure := re.search(r"\bde (\d+)", t)) is not None:
        number = re.compile(rf"(?<!\d){measure.group(1)}(?!\d)")
        same = [p for p in last_products if number.search(normalize(p["nombre"]))]
        if len(same) == 1:
            return same[0], None
    # «ese modelo» se busca entre los del mismo tipo que entendió el modelo (p. ej. rotomartillo).
    kind = product_tokens(normalize(model_items[0][0])) if model_items else []
    if not kind:
        kind = product_tokens(normalize(last_products[0]["nombre"]))
    same_kind = [p for p in last_products if kind and _singular(kind[0]) in normalize(p["nombre"])]
    candidates = same_kind or last_products
    if len(candidates) == 1:
        return candidates[0], None
    if re.search(r"\b(barato|economico)\b", t):
        return min(candidates, key=lambda p: float(p["precio_bs"])), None
    if re.search(r"\bcaro\b", t):
        return max(candidates, key=lambda p: float(p["precio_bs"])), None
    words = [w for w in re.findall(r"[a-z0-9]+", t) if len(w) >= 3 and w not in STOPWORDS]
    scores = [
        sum(bool(re.search(rf"\b{re.escape(w)}", normalize(p["nombre"]))) for w in words)
        for p in candidates
    ]
    best = max(scores)
    if best and scores.count(best) == 1:
        return candidates[scores.index(best)], None
    cantidad = model_items[0][1] if model_items else 1
    disamb = {"query": "ese producto", "cantidad": cantidad, "opciones": candidates[:6]}
    state = {
        "lineas": list((cart or {}).get("lineas") or []),
        "entrega": (cart or {}).get("entrega"),
        "disambiguation": disamb,
        "pending_segments": [],
    }
    return None, disambiguation_reply(state, disamb)


async def add_known_product(
    arm: OrderSystem,
    *,
    tenant_id: str,
    product: dict[str, Any],
    cantidad: int,
    cart: dict[str, Any] | None,
) -> CommerceOutcome:
    """Agrega al carrito un producto que el cliente señaló entre los mostrados."""
    lineas = list((cart or {}).get("lineas") or [])
    entrega: Entrega | None = (cart or {}).get("entrega")
    short = _stock_problem(product, cantidad, lineas, entrega)
    if short is not None:
        return short
    lineas.append(
        {
            "id": product["id"],
            "nombre": product["nombre"],
            "cantidad": cantidad,
            "precio_bs": float(product["precio_bs"]),
        }
    )
    return await _finish_or_continue_cart(
        arm, tenant_id, lineas=lineas, entrega=entrega, pending_segments=[]
    )


def _cart_summary(cart: dict[str, Any]) -> str:
    return "\n".join(
        f"- {ln['cantidad']} × {ln['nombre']} ({_money(ln['precio_bs'])} c/u)"
        for ln in cart["lineas"]
    )


async def quote_cart(arm: OrderSystem, tenant_id: str, cart: dict[str, Any]) -> CommerceOutcome:
    items = [(ln["id"], int(ln["cantidad"])) for ln in cart["lineas"]]
    entrega: Entrega = cart["entrega"]
    aviso = ""
    if entrega == "delivery" and not await delivery_offered(arm, tenant_id):
        entrega, cart = "recojo", {**cart, "entrega": "recojo"}
        aviso = f"{NO_DELIVERY_REPLY}\n"
    cot = await tool_cotizar_carrito(arm, tenant_id=tenant_id, items=items, delivery_type=entrega)
    if (down := _arm_down(cot)) is not None:
        down.pending_cart = cart
        return down
    if not cot.ok:
        return CommerceOutcome(
            handled=True, reply_text=cot.reply_text, pending_cart=cart, action="quote_error"
        )
    amounts = set(cot.authorized_amounts_bs) | {float(ln["precio_bs"]) for ln in cart["lineas"]}
    # Lo que el cliente ve es lo que acepta: al confirmar se exige un snapshot idéntico (ARM #5).
    cart = {k: v for k, v in cart.items() if k != "cotizacion"}
    cart["total_mostrado"] = float(cot.data["total_bs"])
    texto = (
        f"{aviso}Armé tu pedido:\n{_cart_summary(cart)}\n{cot.reply_text}\n"
        "¿Confirmas el pedido? Responde sí o no."
    )
    return CommerceOutcome(
        handled=True,
        reply_text=texto,
        pending_cart=cart,
        authorized_amounts_bs=amounts,
        action="quoted",
    )


# ---------- ARM #5: confirmar solo una cotización persistida y aceptada ----------


def _cents(x: Any) -> int:
    return round(float(x) * 100)


def _quote_matches_cart(quote: dict[str, Any], cart: dict[str, Any]) -> bool:
    """La cotización del ARM es lo que el cliente vio: líneas, precios, entrega y total."""
    if quote.get("tipoEntrega") != cart.get("entrega"):
        return False
    vistas = {
        str(ln["id"]).lower(): (int(ln["cantidad"]), _cents(ln["precio_bs"]))
        for ln in cart.get("lineas") or []
    }
    emitidas = {
        str(ln["productoId"]).lower(): (int(ln["cantidad"]), _cents(ln["precio_unitario_bs"]))
        for ln in quote.get("lineas") or []
    }
    if not vistas or vistas != emitidas:
        return False
    mostrado = cart.get("total_mostrado")
    return mostrado is None or _cents(mostrado) == _cents(quote["total_bs"])


def _cart_from_quote(cart: dict[str, Any], quote: dict[str, Any]) -> dict[str, Any]:
    """Carrito con las líneas exactas del ARM y la referencia que se aceptará."""
    return {
        "lineas": [
            {
                "id": ln["productoId"],
                "nombre": ln["nombre"],
                "cantidad": int(ln["cantidad"]),
                "precio_bs": float(ln["precio_unitario_bs"]),
            }
            for ln in quote["lineas"]
        ],
        "entrega": quote["tipoEntrega"],
        "total_mostrado": float(quote["total_bs"]),
        "cotizacion": {
            "quote_id": quote["quote_id"],
            "version": int(quote["version"]),
            "tipoEntrega": quote["tipoEntrega"],
            "lineas": quote["lineas"],
            "total_bs": float(quote["total_bs"]),
            "vigenteHasta": quote.get("vigenteHasta"),
        },
        **({"direccion": cart["direccion"]} if cart.get("direccion") else {}),
    }


def _describe_changes(cambios: list[dict[str, Any]], cart: dict[str, Any]) -> list[str]:
    nombres = {str(ln["id"]).lower(): ln["nombre"] for ln in cart.get("lineas") or []}
    notas: list[str] = []
    for c in cambios:
        nombre = nombres.get(str(c.get("productoId", "")).lower(), "un producto")
        motivo = c.get("motivo")
        if motivo == "precio":
            notas.append(
                f"- {nombre}: antes {_money(float(c['antes_bs']))}, "
                f"ahora {_money(float(c['ahora_bs']))} c/u"
            )
        elif motivo == "stock":
            notas.append(f"- {nombre}: ya no alcanza el stock para esa cantidad")
        elif motivo == "no_disponible":
            notas.append(f"- {nombre}: ya no está disponible")
        elif motivo == "entrega":
            notas.append("- El negocio ya no ofrece delivery")
    return notas


def _ask_reacceptance(
    cart: dict[str, Any],
    quote_res: ArmToolResult,
    *,
    motivo: str,
    cambios: list[dict[str, Any]] | None = None,
) -> CommerceOutcome:
    """Muestra la nueva cotización del ARM y pide una aceptación nueva. Nunca acepta sola."""
    quote = quote_res.data
    nuevo = _cart_from_quote(cart, quote)
    if motivo == "vencida":
        intro = "La cotización anterior venció. Estos son los montos vigentes:"
    else:
        intro = "Antes de registrar tu pedido revisé los precios y algo cambió:"
    detalle = _describe_changes(cambios or [], cart)
    if quote.get("envioPorCotizar"):
        total = (
            f"Subtotal de productos: {_money(float(quote['subtotal_bs']))}. "
            "El costo de delivery se cotiza después de confirmar el pago del pedido."
        )
    else:
        total = f"Total para recojo en tienda: {_money(float(quote['total_bs']))}."
    partes = [
        intro,
        *detalle,
        _cart_summary(nuevo),
        total,
        "¿Confirmas el pedido con estos montos? Responde sí o no.",
    ]
    return CommerceOutcome(
        handled=True,
        reply_text="\n".join(partes),
        pending_cart=nuevo,
        authorized_amounts_bs=set(quote_res.authorized_amounts_bs)
        | {float(c[k]) for c in cambios or [] for k in ("antes_bs", "ahora_bs") if k in c},
        action="quote_changed",
    )


async def confirm_cart(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    cart: dict[str, Any],
) -> CommerceOutcome:
    """El pedido nace solo de una cotización del ARM idéntica a lo que el cliente aceptó (ARM #5).

    Sin referencia guardada se emite una ahora (clave del mensaje que confirma): si coincide con
    lo mostrado se confirma en el mismo turno; si no, se muestra y se pide aceptar otra vez.
    """
    entrega: Entrega = cart["entrega"]
    items = [(ln["id"], int(ln["cantidad"])) for ln in cart["lineas"]]
    stored = cart.get("cotizacion")
    quote: dict[str, Any] | None = (
        stored if isinstance(stored, dict) and _quote_matches_cart(stored, cart) else None
    )
    if quote is None:
        emitted = await tool_emitir_cotizacion(
            arm,
            tenant_id=tenant_id,
            resource_id=resource_id,
            items=items,
            delivery_type=entrega,
            kapso_message_id=message_id,
        )
        if (down := _arm_down(emitted)) is not None:
            down.pending_cart = cart
            return down
        if not emitted.ok:
            if emitted.error_code == "operacion_no_encontrada":
                # ARM anterior a #5: flujo legado (el ARM nuevo lo cierra por credencial).
                return await _legacy_create_order(
                    arm,
                    tenant_id=tenant_id,
                    resource_id=resource_id,
                    message_id=message_id,
                    cart=cart,
                )
            return CommerceOutcome(
                handled=True, reply_text=emitted.reply_text, pending_cart=cart, action="quote_error"
            )
        if not _quote_matches_cart(emitted.data, cart):
            return _ask_reacceptance(cart, emitted, motivo="cambiada")
        quote = emitted.data

    res = await tool_confirmar_cotizacion(
        arm,
        tenant_id=tenant_id,
        resource_id=resource_id,
        quote_id=str(quote["quote_id"]),
        version=int(quote["version"]),
        kapso_message_id=message_id,
        direccion=cart.get("direccion"),
    )
    if (down := _arm_down(res)) is not None:
        down.pending_cart = cart
        return down
    if res.ok:
        return CommerceOutcome(
            handled=True,
            reply_text=res.reply_text,
            pending_cart=None,
            authorized_amounts_bs=res.authorized_amounts_bs,
            authorized_order_codes=res.authorized_order_codes,
            action="order_created",
        )
    detalles = res.data.get("detalles") or {}
    if res.error_code == "cotizacion_no_vigente" and detalles.get("pedidoCodigo"):
        codigo = str(detalles["pedidoCodigo"]).upper()
        return CommerceOutcome(
            handled=True,
            reply_text=(
                f"Tu pedido {codigo} ya está registrado. Queda pendiente de pago: envía tu "
                "comprobante para que una persona lo valide."
            ),
            pending_cart=None,
            authorized_order_codes={codigo},
            action="order_already_created",
        )
    if res.error_code in ("cotizacion_cambiada", "cotizacion_vencida", "cotizacion_no_vigente"):
        fresh = await tool_emitir_cotizacion(
            arm,
            tenant_id=tenant_id,
            resource_id=resource_id,
            items=items,
            delivery_type=entrega,
            kapso_message_id=message_id,
            step="reemitir_cotizacion",
        )
        if (down := _arm_down(fresh)) is not None:
            down.pending_cart = cart
            return down
        if not fresh.ok:
            return CommerceOutcome(
                handled=True, reply_text=fresh.reply_text, pending_cart=cart, action="quote_error"
            )
        motivo = "vencida" if res.error_code == "cotizacion_vencida" else "cambiada"
        return _ask_reacceptance(
            cart, fresh, motivo=motivo, cambios=list(detalles.get("cambios") or [])
        )
    return CommerceOutcome(
        handled=True, reply_text=res.reply_text, pending_cart=cart, action="order_error"
    )


async def _legacy_create_order(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    cart: dict[str, Any],
) -> CommerceOutcome:
    res = await tool_crear_pedido(
        arm,
        tenant_id=tenant_id,
        resource_id=resource_id,
        items=[(ln["id"], int(ln["cantidad"])) for ln in cart["lineas"]],
        delivery_type=cart["entrega"],
        kapso_message_id=message_id,
    )
    if (down := _arm_down(res)) is not None:
        down.pending_cart = cart
        return down
    if not res.ok:
        return CommerceOutcome(
            handled=True, reply_text=res.reply_text, pending_cart=cart, action="order_error"
        )
    return CommerceOutcome(
        handled=True,
        reply_text=res.reply_text,
        pending_cart=None,
        authorized_amounts_bs=res.authorized_amounts_bs,
        authorized_order_codes=res.authorized_order_codes,
        action="order_created",
    )


ORDINAL_WORDS: dict[str, int] = {
    "1": 1,
    "uno": 1,
    "primero": 1,
    "primera": 1,
    "primer": 1,
    "2": 2,
    "dos": 2,
    "segundo": 2,
    "segunda": 2,
    "3": 3,
    "tres": 3,
    "tercero": 3,
    "tercera": 3,
    "tercer": 3,
}


async def replace_line(
    arm: OrderSystem,
    *,
    tenant_id: str,
    cart: dict[str, Any],
    line_id: str,
    product: dict[str, Any],
) -> CommerceOutcome:
    """Cambia un producto del carrito por otro, con la misma cantidad y el precio de hoy."""
    lines = [dict(ln) for ln in cart.get("lineas") or []]
    old = next(ln for ln in lines if str(ln["id"]) == line_id)
    res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=str(product["nombre"]))
    if (down := _arm_down(res)) is not None:
        down.pending_cart = cart
        return down
    fresh = next(
        (p for p in res.data.get("productos", []) if str(p["id"]) == str(product["id"])), None
    )
    if fresh is not None:
        product = _product_ref(Producto.model_validate(fresh))
    rest = [ln for ln in lines if str(ln["id"]) != line_id]
    cantidad = int(old["cantidad"])
    entrega: Entrega | None = cart.get("entrega")
    short = _stock_problem(product, cantidad, rest, entrega)
    if short is not None:
        short.pending_cart = cart
        return short
    rest.insert(
        lines.index(old),
        {
            "id": product["id"],
            "nombre": product["nombre"],
            "cantidad": cantidad,
            "precio_bs": float(product["precio_bs"]),
        },
    )
    out = await _finish_or_continue_cart(
        arm, tenant_id, lineas=rest, entrega=entrega, pending_segments=[]
    )
    out.reply_text = f"Cambié «{old['nombre']}» por «{product['nombre']}».\n{out.reply_text}"
    return out


async def rebuild_cart(
    arm: OrderSystem, *, tenant_id: str, lines: list[dict[str, Any]], entrega: Any
) -> CommerceOutcome:
    """Arma de nuevo un pedido anterior con lo que hay hoy: precio y stock del ARM."""
    rebuilt: list[dict[str, Any]] = []
    missing: list[str] = []
    for line in lines:
        res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=str(line["nombre"]))
        if (down := _arm_down(res)) is not None:
            return down
        found = next(
            (p for p in res.data.get("productos", []) if str(p["id"]) == str(line["id"])), None
        )
        cantidad = int(line["cantidad"])
        product = None if found is None else _product_ref(Producto.model_validate(found))
        if product is None or _stock_problem(product, cantidad, rebuilt, entrega) is not None:
            missing.append(str(line["nombre"]))
            continue
        rebuilt.append(
            {
                "id": product["id"],
                "nombre": product["nombre"],
                "cantidad": cantidad,
                "precio_bs": float(product["precio_bs"]),
            }
        )
    gone = f"Ya no hay suficiente de: {', '.join(missing)}." if missing else ""
    if not rebuilt:
        return CommerceOutcome(
            handled=True, reply_text=f"{gone} ¿Buscamos algo parecido?", action="out_of_stock"
        )
    out = await _finish_or_continue_cart(
        arm, tenant_id, lineas=rebuilt, entrega=entrega, pending_segments=[]
    )
    if gone:
        out.reply_text = f"{gone}\n{out.reply_text}"
    return out


def _match_option_choice(text_norm: str, opciones: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Elige opción por código, número/ordinal ('el segundo') o nombre parcial ('650W')."""
    if not opciones:
        return None
    # 1) Por código de producto (id)
    for opt in opciones:
        opt_id = normalize(str(opt["id"]))
        if opt_id and opt_id in text_norm:
            return opt

    # 2) «la de 3», «el de 650»: la medida del nombre manda sobre la posición en la lista
    measure = re.search(r"\bde (\d+)\b", text_norm)
    if measure:
        number = re.compile(rf"(?<!\d){measure.group(1)}(?!\d)")
        same = [o for o in opciones if number.search(normalize(str(o["nombre"])))]
        if len(same) == 1:
            return same[0]

    if best := _by_superlative(text_norm, opciones):
        return best

    # 2b) Por número u ordinal ('1', 'el segundo', 'la primera')
    words = re.findall(r"[a-z0-9]+", text_norm)
    _ordinals_explicit = ("primero", "primera", "segundo", "segunda", "tercero", "tercera")
    for w in words:
        if w in ORDINAL_WORDS:
            idx = ORDINAL_WORDS[w] - 1
            if 0 <= idx < len(opciones) and (len(words) <= 3 or w in _ordinals_explicit):
                return opciones[idx]

    # 3) Por nombre parcial (ej. 'el de 650W', 'dame la blanca')
    choice_tokens = [
        t
        for t in words
        if t not in STOPWORDS
        and t not in ("opcion", "numero", "nro", "prefiero", "elige", "elijo")
        and len(t) >= 2
    ]
    if not choice_tokens:
        return None

    scored: list[tuple[int, dict[str, Any]]] = []
    for opt in opciones:
        hay = normalize(f"{opt['nombre']} {opt['id']}")
        hits = sum(1 for tok in choice_tokens if _singular(tok) in hay or tok in hay)
        if hits > 0:
            scored.append((hits, opt))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def disambiguation_reply(
    cart: dict[str, Any], disamb: dict[str, Any], *, prefix: str = ""
) -> CommerceOutcome:
    opciones: list[dict[str, Any]] = disamb["opciones"]
    lista = "\n".join(
        f"{i}. {opt['nombre']}: {_money(float(opt['precio_bs']))}"
        + (" — agotado" if float(opt.get("stock", 1)) <= 0 else "")
        for i, opt in enumerate(opciones, start=1)
    )
    cant_txt = f" (×{disamb['cantidad']})" if int(disamb.get("cantidad", 1)) > 1 else ""
    intro = f"{prefix}\n" if prefix else ""
    return CommerceOutcome(
        handled=True,
        reply_text=(
            f"{intro}Tengo varias opciones para «{disamb['query']}»{cant_txt}:\n{lista}\n"
            "¿Cuál prefieres? Puedes responder con el número, nombre o código."
        ),
        pending_cart=cart,
        authorized_amounts_bs={float(opt["precio_bs"]) for opt in opciones},
        action="ambiguous",
    )


async def _finish_or_continue_cart(
    arm: OrderSystem,
    tenant_id: str,
    *,
    lineas: list[dict[str, Any]],
    entrega: Entrega | None,
    pending_segments: list[dict[str, Any]],
) -> CommerceOutcome:
    """Resuelve los segmentos pendientes uno por uno sin perder las líneas ya claras."""
    remaining = list(pending_segments)
    resolved = list(lineas)

    while remaining:
        seg_info = remaining.pop(0)
        tokens: list[str] = seg_info["tokens"]
        cantidad = int(seg_info["cantidad"])
        query_str = " ".join(_singular(t) for t in tokens)

        res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=query_str)
        if (down := _arm_down(res)) is not None:
            if resolved:
                down.pending_cart = {
                    "lineas": resolved,
                    "entrega": entrega,
                    "pending_segments": [seg_info, *remaining],
                }
            return down

        productos = [Producto.model_validate(p) for p in res.data.get("productos", [])]
        elegido, opciones = pick_product(tokens, productos)
        if elegido is None and (wanted := seg_info.get("medidas")):
            # «bisagra de 3"»: la medida que dijo el cliente decide entre las opciones.
            same = [p for p in opciones if wanted <= measures(normalize(p.nombre))]
            if len(same) == 1:
                elegido = same[0]
        if elegido is None and (number := seg_info.get("numero")):
            same = [p for p in opciones if _has_number(p.nombre, number)]
            if len(same) == 1:
                elegido = same[0]
        if elegido is None and not opciones:
            return CommerceOutcome(
                handled=True,
                reply_text=(
                    f"No encontré «{' '.join(tokens)}» en el catálogo. "
                    "¿Me dices cómo se llama o qué necesitas?"
                ),
                pending_cart={"lineas": resolved, "entrega": entrega} if resolved else None,
                action="not_found",
            )
        if elegido is None:
            disamb = {
                "query": " ".join(tokens),
                "cantidad": cantidad,
                "opciones": [_product_ref(p) for p in opciones],
            }
            cart_state: dict[str, Any] = {
                "lineas": resolved,
                "entrega": entrega,
                "disambiguation": disamb,
                "pending_segments": remaining,
            }
            return disambiguation_reply(cart_state, disamb)

        short = _stock_problem(_product_ref(elegido), cantidad, resolved, entrega)
        if short is not None:
            return short

        _add_line(
            resolved,
            {
                "id": elegido.id,
                "nombre": elegido.nombre,
                "cantidad": cantidad,
                "precio_bs": float(elegido.precio_bs),
            },
            sumar=bool(seg_info.get("sumar")),
        )

    # Si el negocio no hace delivery no hay nada que preguntar: es recojo.
    if entrega is None and not await delivery_offered(arm, tenant_id):
        entrega = "recojo"
    cart: dict[str, Any] = {"lineas": resolved, "entrega": entrega}
    if entrega is not None:
        return await quote_cart(arm, tenant_id, cart)

    amounts = {float(ln["precio_bs"]) for ln in resolved}
    resumen = "\n".join(
        f"- {ln['cantidad']} × {ln['nombre']} ({_money(ln['precio_bs'])} c/u)" for ln in resolved
    )
    return CommerceOutcome(
        handled=True,
        reply_text=(
            f"Esto es lo que entendí:\n{resumen}\n¿Lo recoges en tienda o prefieres delivery?"
        ),
        pending_cart=cart,
        authorized_amounts_bs=amounts,
        action="cart_started",
    )


async def choose_option(
    arm: OrderSystem,
    tenant_id: str,
    cart: dict[str, Any],
    chosen: dict[str, Any],
    text_norm: str,
) -> CommerceOutcome:
    """El cliente eligió una de las opciones pendientes."""
    disamb = cart["disambiguation"]
    cantidad = int(disamb.get("cantidad", 1))
    lineas = list(cart.get("lineas") or [])
    entrega: Entrega | None = cart.get("entrega")
    short = _stock_problem(chosen, cantidad, lineas, entrega)
    if short is not None:
        return short
    delivery, recojo = bool(DELIVERY_RE.search(text_norm)), bool(RECOJO_RE.search(text_norm))
    if delivery != recojo:
        entrega = "delivery" if delivery else "recojo"
    _add_line(
        lineas,
        {
            "id": chosen["id"],
            "nombre": chosen["nombre"],
            "cantidad": cantidad,
            "precio_bs": float(chosen["precio_bs"]),
        },
        sumar=False,
    )
    return await _finish_or_continue_cart(
        arm,
        tenant_id,
        lineas=lineas,
        entrega=entrega,
        pending_segments=list(cart.get("pending_segments") or []),
    )


async def _resolve_cart(
    arm: OrderSystem, tenant_id: str, text_norm: str, cart: dict[str, Any] | None = None
) -> CommerceOutcome:
    """Busca cada producto y arma el carrito; pregunta los dudosos sin perder los claros."""
    segmentos = [s for s in SEGMENT_SPLIT_RE.split(text_norm) if product_tokens(s)]
    if not segmentos:
        return CommerceOutcome(handled=False)

    # Detectar si el cliente ya indicó entrega en el mismo mensaje
    delivery, recojo = bool(DELIVERY_RE.search(text_norm)), bool(RECOJO_RE.search(text_norm))
    entrega: Entrega | None = ("delivery" if delivery else "recojo") if delivery != recojo else None

    pending_segments = [
        {
            "tokens": product_tokens(seg),
            "cantidad": parse_quantity(seg),
            "sumar": bool(MORE_RE.search(text_norm)),
            "medidas": measures(seg),
            "numero": said_number(seg),
        }
        for seg in segmentos[:5]
    ]
    return await _finish_or_continue_cart(
        arm,
        tenant_id,
        lineas=[dict(ln) for ln in (cart or {}).get("lineas") or []],
        entrega=entrega or (cart or {}).get("entrega"),
        pending_segments=pending_segments,
    )


async def handle_commerce_turn(
    arm: OrderSystem,
    *,
    tenant_id: str,
    resource_id: str,
    message_id: str,
    text: str,
    pending_cart: dict[str, Any] | None,
    read_only: bool = False,
) -> CommerceOutcome:
    """Decide por código qué hacer con el mensaje. `handled=False` → lo atiende el especialista."""
    t = normalize(text)
    if not t:
        return CommerceOutcome(handled=False, pending_cart=pending_cart)

    # 1) Carrito en curso: el cliente responde al paso que le pedimos.
    if pending_cart:
        if (removed := remove_from_cart(text, pending_cart)) is not None:
            return removed
        if (
            not pending_cart.get("disambiguation")
            and PURCHASE_RE.search(t)
            and product_tokens(t)
            and not (CONFIRM_RE.match(t) or DELIVERY_RE.search(t) or RECOJO_RE.search(t))
        ):
            added = await _resolve_cart(arm, tenant_id, t, pending_cart)
            if added.handled:
                added.pending_cart = added.pending_cart or pending_cart
                return added
        if CHANGE_RE.search(t):
            return CommerceOutcome(
                handled=True,
                reply_text=(
                    "¿Qué quieres cambiar? Dime el producto y la cantidad, "
                    "o escribe «cancelar» para descartar el pedido."
                ),
                pending_cart=pending_cart,
                action="ask_change",
            )
        if DENY_RE.match(t):
            return CommerceOutcome(
                handled=True,
                reply_text=(
                    "Vale, no hago el pedido. Me queda anotado lo que estabas viendo, "
                    "por si quieres retomarlo."
                ),
                pending_cart=None,
                action="cart_cancelled",
            )
        # 1a) Desambiguación de producto en curso (Tarea 4)
        disamb = pending_cart.get("disambiguation")
        if isinstance(disamb, dict):
            delivery, recojo = bool(DELIVERY_RE.search(t)), bool(RECOJO_RE.search(t))
            chosen = (
                None
                if _is_new_question(text)
                else _match_option_choice(t, list(disamb.get("opciones") or []))
            )
            if chosen is not None:
                return await choose_option(arm, tenant_id, pending_cart, chosen, t)
            if delivery != recojo:
                nueva_entrega: Entrega = "delivery" if delivery else "recojo"
                updated_cart = {**pending_cart, "entrega": nueva_entrega}
                etiqueta = "delivery" if nueva_entrega == "delivery" else "recojo en tienda"
                return disambiguation_reply(
                    updated_cart,
                    disamb,
                    prefix=f"Anoté {etiqueta}. Ahora necesito que elijas el producto:",
                )
            # No contesta la pregunta: se atiende lo que dijo y la elección queda pendiente.
            return CommerceOutcome(handled=False, pending_cart=pending_cart)
        if pending_cart.get("entrega") is None:
            delivery, recojo = bool(DELIVERY_RE.search(t)), bool(RECOJO_RE.search(t))
            if delivery != recojo:
                cart = {**pending_cart, "entrega": "delivery" if delivery else "recojo"}
                return await quote_cart(arm, tenant_id, cart)
            if TOTAL_QUESTION_RE.search(t):
                subtotal = sum(
                    float(ln["precio_bs"]) * int(ln["cantidad"]) for ln in pending_cart["lineas"]
                )
                return CommerceOutcome(
                    handled=True,
                    reply_text=(
                        f"{_cart_summary(pending_cart)}\nSubtotal de productos: "
                        f"{_money(subtotal)}.\n¿Lo recoges en tienda o prefieres delivery?"
                    ),
                    pending_cart=pending_cart,
                    authorized_amounts_bs={subtotal}
                    | {float(ln["precio_bs"]) for ln in pending_cart["lineas"]},
                    action="ask_delivery",
                )
            return CommerceOutcome(
                handled=True,
                reply_text="¿Prefieres recoger en tienda o delivery?",
                pending_cart=pending_cart,
                action="ask_delivery",
            )
        if CONFIRM_RE.match(t) and CONDITIONAL_RE.search(t):
            return conditional_confirm_outcome(pending_cart)
        if CONFIRM_RE.match(t) and claims_payment(t):
            return CommerceOutcome(
                handled=True,
                reply_text=NOT_CREATED_YET,
                pending_cart=pending_cart,
                action="remind_confirm",
            )
        if CONFIRM_RE.match(t):
            if read_only:
                return CommerceOutcome(
                    handled=True,
                    reply_text=(
                        "En este momento solo puedo responder consultas informativas "
                        "(catálogo, precios, estado de pedidos, horarios y políticas). "
                        "No puedo registrar pedidos, comprobantes, cancelaciones, entregas "
                        "ni devoluciones ahora mismo."
                    ),
                    pending_cart=pending_cart,
                    action="read_only_blocked",
                )
            return await confirm_cart(
                arm,
                tenant_id=tenant_id,
                resource_id=resource_id,
                message_id=message_id,
                cart=pending_cart,
            )
        # Otro tema con carrito abierto: se recuerda, no se pierde.
        if not (PURCHASE_RE.search(t) or CATALOG_RE.search(t) or STATUS_RE.search(t)):
            return CommerceOutcome(
                handled=True,
                reply_text="Tengo tu pedido armado. ¿Lo confirmas? Responde sí o no.",
                pending_cart=pending_cart,
                action="remind_confirm",
            )

    if SKIP_RE.search(t):
        return CommerceOutcome(handled=False, pending_cart=pending_cart)

    # 2) Estado de un pedido (siempre del propio cliente: el ARM filtra por resource_id).
    if STATUS_RE.search(t):
        m = ORDER_CODE_RE.search(text)
        res = await tool_consultar_pedido(
            arm,
            tenant_id=tenant_id,
            resource_id=resource_id,
            order_code=m.group(0).upper() if m else None,
        )
        return CommerceOutcome(
            handled=True,
            reply_text=res.reply_text,
            pending_cart=pending_cart,
            authorized_amounts_bs=res.authorized_amounts_bs,
            authorized_order_codes=res.authorized_order_codes,
            action="order_status",
        )

    # 3) Quiere comprar: se arma el carrito con productos reales.
    if PURCHASE_RE.search(t) or QTY_LEAD_RE.match(t):
        if read_only:
            return CommerceOutcome(
                handled=True,
                reply_text=(
                    "En este momento solo puedo responder consultas informativas "
                    "(catálogo, precios, estado de pedidos, horarios y políticas). "
                    "No puedo registrar pedidos, comprobantes, cancelaciones, entregas "
                    "ni devoluciones ahora mismo."
                ),
                pending_cart=pending_cart,
                action="read_only_blocked",
            )
        out = await _resolve_cart(arm, tenant_id, t)
        if out.handled and out.pending_cart is None:
            out.pending_cart = pending_cart
        return out

    # 4) Pregunta de catálogo o precio: respuesta con datos reales del ARM.
    if CATALOG_RE.search(t):
        tokens = product_tokens(t)
        res = await tool_buscar_catalogo(
            arm, tenant_id=tenant_id, query=" ".join(_singular(t) for t in tokens) or None
        )
        return CommerceOutcome(
            handled=True,
            reply_text=res.reply_text,
            pending_cart=pending_cart,
            authorized_amounts_bs=res.authorized_amounts_bs,
            action="catalog",
        )

    return CommerceOutcome(handled=False, pending_cart=pending_cart)


# ---------------------------------------------------------------- con datos ya extraídos


# «y esas cuánto salían»: señalan o preguntan precio, no nombran un producto.
_POINTING_RE = re.compile(
    r"^(es[eao]s?|est[eao]s?|aquel\w*|sal(e|en|ia|ian)|cuest\w+|costab\w+|val(e|en|ia|ian)|"
    r"otr[oa]s?|tambien|pues|entonces)$"
)


def _query_words(query: str) -> str | None:
    """Palabras de producto que el modelo extrajo; `None` = mostrar el catálogo."""
    tokens = [t for t in product_tokens(normalize(query)) if not _POINTING_RE.match(t)]
    return " ".join(_singular(t) for t in tokens) or None


async def _only_catalog_words(arm: OrderSystem, tenant_id: str, words: str | None) -> str | None:
    """De una frase larga («cuánto el candado y cómo puedo pagar») se busca lo que hay en tienda."""
    if not words or len(words.split()) < 3:
        return words
    res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=None)
    hays = " | ".join(_haystack(Producto.model_validate(p)) for p in res.data.get("productos", []))
    known = [w for w in words.split() if re.search(rf"\b{re.escape(w)}", hays)]
    return " ".join(known) or words


def only_points(query: str) -> bool:
    """La frase señala algo («esas», «cuánto salían») sin nombrar ningún producto."""
    tokens = product_tokens(normalize(query))
    return bool(tokens) and all(_POINTING_RE.match(t) for t in tokens)


def _shown_products(res: ArmToolResult) -> list[dict[str, Any]]:
    return [_product_ref(Producto.model_validate(p)) for p in res.data.get("productos", [])[:10]]


async def list_catalog_categories(arm: OrderSystem, *, tenant_id: str) -> list[str]:
    """Devuelve las categorías reales activas del negocio desde el ARM."""
    res = await tool_buscar_catalogo(arm, tenant_id=tenant_id, query=None)
    if res.unavailable:
        return []
    cats: list[str] = []
    for raw in res.data.get("productos", []):
        cat = str(raw.get("categoria") or "").strip()
        if cat and cat not in cats:
            cats.append(cat)
    return cats


def _names_nothing_asked(said: str, words: str | None) -> bool:
    """El cliente no escribió ninguna palabra del producto buscado (vino del hilo)."""
    asked = set((words or "").split())
    return (
        bool(said.strip()) and bool(asked) and not (set((_query_words(said) or "").split()) & asked)
    )


async def search_catalog_outcome(
    arm: OrderSystem,
    *,
    tenant_id: str,
    query: str,
    pending_cart: dict[str, Any] | None,
    ancla: dict[str, Any] | None = None,
    single_product_id: str | None = None,
    said: str = "",
) -> CommerceOutcome:
    """Consulta de catálogo o precio usando el producto que identificó el modelo."""
    from nova.execution.rescate import format_not_sold_reply

    limit = price_limit(said)
    sizes = measures(normalize(said)) | measures(normalize(query))
    cleaned = MEASURE_RE.sub(" ", _BUDGET_RE.sub(" ", normalize(query)))
    words = await _only_catalog_words(arm, tenant_id, _query_words(cleaned))
    res = await tool_buscar_catalogo(
        arm,
        tenant_id=tenant_id,
        query=words,
        max_price=limit,
        keep=(lambda p: sizes <= measures(normalize(p.nombre))) if sizes else None,
        # Agente #11: «¿hay algo que pueda considerar?» no nombra el producto (lo puso el hilo):
        # pide alternativas. «Un taladro, máximo 300» sí lo nombra: no se ofrece otra cosa.
        offer_alternatives=_names_nothing_asked(said, words),
    )
    products = _shown_products(res)

    if single_product_id and products:
        matched = [p for p in products if str(p.get("id")) == single_product_id]
        if matched:
            p = matched[0]
            price_bs = float(p["precio_bs"])
            desc = f" — {p['descripcion']}" if p.get("descripcion") else ""
            stock_note = " — agotado" if p.get("stock") == 0 else ""
            reply = f"- {p['nombre']} ({p['id']}): Bs {price_bs:.2f}{stock_note}{desc}"
            return CommerceOutcome(
                handled=True,
                reply_text=reply,
                pending_cart=pending_cart,
                authorized_amounts_bs={price_bs},
                action="product_detail",
                products=matched,
            )

    if not res.unavailable and words and not products:
        cats = await list_catalog_categories(arm, tenant_id=tenant_id)
        return CommerceOutcome(
            handled=True,
            reply_text=format_not_sold_reply(words, categories=cats, ancla=ancla),
            pending_cart=pending_cart,
            authorized_amounts_bs=set(),
            action="not_sold",
            products=[],
        )

    reply, action = res.reply_text, "arm_unavailable" if res.unavailable else "catalog"
    if missing := _only_similar(words, res):
        reply = reply.replace(
            "Productos disponibles:",
            f"No tengo «{missing}» como tal. Lo más parecido es:",
            1,
        )
        action = "catalog_close"
    return CommerceOutcome(
        handled=True,
        reply_text=reply,
        pending_cart=pending_cart,
        authorized_amounts_bs=res.authorized_amounts_bs,
        action=action,
        products=products,
    )


def _only_similar(words: str | None, res: ArmToolResult) -> str:
    """La palabra buscada no nombra ningún producto («martillo» dentro de «rotomartillo»)."""
    found = [Producto.model_validate(p) for p in res.data.get("productos", [])]
    if not words or not found:
        return ""
    hays = " | ".join(_haystack(p) for p in found)
    return next((w for w in words.split() if not re.search(rf"\b{re.escape(w)}", hays)), "")


# Cómo le dicen algunas cosas aquí y cómo figuran en el catálogo.
_LOCAL_NAMES = {"chapa": "cerradur", "foco": "bombill"}


def _root(word: str) -> str:
    """«pintar» debe encontrar «pintura»: a los verbos se les quita la terminación."""
    if word in _LOCAL_NAMES:
        return _LOCAL_NAMES[word]
    if len(word) >= 6 and word.endswith(("ar", "er", "ir")):
        return word[:-2]
    return _singular(word)


async def advice_candidates(
    arm: OrderSystem, *, tenant_id: str, query: str, last_products: list[dict[str, Any]]
) -> list[Producto]:
    """Lo que sirve para comparar: lo ya visto y lo de su misma categoría, también más barato."""
    res = await tool_buscar_catalogo(arm, tenant_id=tenant_id)
    catalog = [Producto.model_validate(p) for p in res.data.get("productos", [])]
    seen = {p["id"] for p in last_products[:6]}
    words = [_root(w) for w in product_tokens(normalize(query))]
    named = {
        p.id for p in catalog if any(re.search(rf"\b{re.escape(w)}", _haystack(p)) for w in words)
    }
    categories = {p.categoria for p in catalog if p.id in seen | named}
    chosen = [p for p in catalog if p.categoria in categories]
    chosen.sort(key=lambda p: (p.id not in seen, p.stock <= 0, p.precio_bs))
    return chosen[:10]


async def build_cart_outcome(
    arm: OrderSystem,
    *,
    tenant_id: str,
    items: list[tuple[str, int]],
    text: str,
    cart: dict[str, Any] | None = None,
) -> CommerceOutcome:
    """Arma el carrito con los productos y cantidades que identificó el modelo."""
    t = normalize(text)
    delivery, recojo = bool(DELIVERY_RE.search(t)), bool(RECOJO_RE.search(t))
    entrega: Entrega | None = ("delivery" if delivery else "recojo") if delivery != recojo else None
    lineas = [dict(ln) for ln in (cart or {}).get("lineas") or []]
    entrega = entrega or (cart or {}).get("entrega")
    segments = []
    for name, qty in items[:5]:
        tokens = product_tokens(normalize(name))
        ya_esta = any(
            all(_singular(tok) in normalize(str(ln["nombre"])) for tok in tokens) for ln in lineas
        )
        # El modelo repite lo que ya estaba: si el cliente no lo nombró ahora, no se toca.
        if not tokens or (ya_esta and not _mentions(t, name)):
            continue
        sumar = bool(MORE_RE.search(t)) and _mentions(t, name)
        wanted = measures(normalize(name)) or (measures(t) if len(items) == 1 else set())
        segments.append(
            {
                "tokens": tokens,
                "cantidad": max(1, min(999, qty)),
                "sumar": sumar,
                "medidas": wanted,
                "numero": said_number(normalize(name))
                or (said_number(t) if len(items) == 1 else None),
            }
        )
    if not segments:
        return CommerceOutcome(handled=False)
    return await _finish_or_continue_cart(
        arm, tenant_id, lineas=lineas, entrega=entrega, pending_segments=segments
    )


REMOVE_RE = re.compile(r"\b(quita\w*|saca\w*|elimina\w*|borra\w*|ya no quiero)\b")
MORE_RE = re.compile(r"\b(mas|otro|otra|otros|otras|adicional\w*)\b")


def _mentions(text_norm: str, name: str) -> bool:
    hay = normalize(name)
    return any(_singular(tok) in hay for tok in product_tokens(text_norm))


def remove_from_cart(text: str, cart: dict[str, Any]) -> CommerceOutcome | None:
    """«quita los candados»: saca solo lo que el cliente nombró."""
    t = normalize(text)
    lineas = list(cart.get("lineas") or [])
    if not REMOVE_RE.search(t) or not lineas:
        return None
    kept = [ln for ln in lineas if not _mentions(t, str(ln["nombre"]))]
    if len(kept) == len(lineas):
        return None
    if not kept:
        return CommerceOutcome(
            handled=True,
            reply_text="Saqué todo del carrito. Si lo quieres de vuelta, dímelo.",
            pending_cart=None,
            action="cart_cancelled",
        )
    nuevo = {"lineas": kept, "entrega": cart.get("entrega")}
    total = sum(float(ln["precio_bs"]) * int(ln["cantidad"]) for ln in kept)
    paso = "¿Confirmas el pedido?" if nuevo["entrega"] else "¿Lo recoges en tienda o por delivery?"
    return CommerceOutcome(
        handled=True,
        reply_text=(
            f"Listo, lo saqué. Queda:\n{_cart_summary(nuevo)}\n"
            f"Subtotal de productos: {_money(total)}.\n{paso}"
        ),
        pending_cart=nuevo,
        authorized_amounts_bs={total} | {float(ln["precio_bs"]) for ln in kept},
        action="cart_view",
    )


def _add_line(lineas: list[dict[str, Any]], nueva: dict[str, Any], *, sumar: bool) -> None:
    """Agrega sin duplicar: repetir un producto cambia su cantidad («otros 2» la suma)."""
    for line in lineas:
        if line["id"] == nueva["id"]:
            line["cantidad"] = int(nueva["cantidad"]) + (int(line["cantidad"]) if sumar else 0)
            return
    lineas.append(nueva)


def _is_new_question(text: str) -> bool:
    return "?" in text and bool(CATALOG_RE.search(normalize(text)))


def is_cart_reply(text: str, cart: dict[str, Any]) -> bool:
    """True si el mensaje contesta el paso pendiente del carrito."""
    t = normalize(text)
    if remove_from_cart(text, cart) is not None:
        return True
    if CONFIRM_RE.match(t) or DENY_RE.match(t) or CHANGE_RE.search(t):
        return True
    if TOTAL_QUESTION_RE.search(t):
        return True
    if DELIVERY_RE.search(t) or RECOJO_RE.search(t):
        return "?" not in text
    disamb = cart.get("disambiguation")
    if isinstance(disamb, dict) and not _is_new_question(text):
        return _match_option_choice(t, list(disamb.get("opciones") or [])) is not None
    return False
