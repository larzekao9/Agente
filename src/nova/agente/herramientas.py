"""Las herramientas que Claude puede usar y los controles que el código no le deja saltar.

Controles (los aplica este archivo, no el modelo):
- Precios, totales y stock salen del sistema del negocio; Claude solo los comunica.
- Un pedido se crea solo si en el turno ANTERIOR se mostró el resumen armado por el código y el
  cliente respondió que sí. Igual para cancelar un pedido.
- No hay herramienta para confirmar pagos, dar descuentos ni cambiar precios.
- El negocio y el cliente los pone el servidor: ninguna herramienta los recibe del modelo.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import structlog

from nova.agente import catalogo
from nova.arm.client import ArmApiError, ArmUnavailableError, OrderSystem
from nova.execution.commerce_flow import normalize

logger = structlog.get_logger(__name__)

MAX_BUSQUEDA = 12

# «sí», «dale», «confirmo», «ya, ármalo»… sin un «no» suelto delante.
_SI_RE = re.compile(
    r"\b(si|sii+|sip|claro|dale|ok|okey|okay|listo|confirmo|confirmado|de una|ya|bueno|perfecto|"
    r"correcto|hazlo|armalo|mandalo|procede|adelante|eso|exacto|asi es|va)\b"
)
_NO_RE = re.compile(r"\b(no|nop|nel|todavia|espera|esperame|cancela|cambia|pero)\b")


def dijo_que_si(texto: str) -> bool:
    """Un sí corto y sin negación. Es el único paso que deja crear o cancelar un pedido."""
    t = normalize(texto)
    if len(t) > 80 or _NO_RE.search(t):
        return False
    return bool(_SI_RE.search(t)) or "confirm" in t


def _item_schema() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "properties": {
                "producto_id": {"type": "string", "description": "El id exacto, p. ej. PL-001"},
                "cantidad": {"type": "integer", "minimum": 1, "maximum": 999},
            },
            "required": ["producto_id", "cantidad"],
        },
    }


ENTREGA = {"type": "string", "enum": ["recojo", "delivery"]}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "ver_catalogo",
        "description": (
            "Precio y stock de todos los productos, si la tienda tiene pocos. Con un catálogo "
            "grande devuelve el mapa por categorías: entonces usa ver_categoria."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "ver_categoria",
        "description": (
            "Productos de una categoría del mapa, con precio y stock (de a 80; usa `pagina` para "
            "ver más). Úsala para recomendar o cuando el cliente describe algo sin nombrarlo."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "categoria": {"type": "string"},
                "pagina": {"type": "integer", "minimum": 1},
            },
            "required": ["categoria"],
        },
    },
    {
        "name": "buscar_productos",
        "description": (
            "Busca productos por palabras y por sentido («algo para cortar fierro») y devuelve "
            "el detalle completo con descripción. Lo que no aparece aquí ni en el mapa no existe."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"consulta": {"type": "string"}},
            "required": ["consulta"],
        },
    },
    {
        "name": "cotizar",
        "description": (
            "Calcula el total exacto de una lista de productos. Úsala SIEMPRE que digas un total "
            "o una suma: nunca sumes tú."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"items": _item_schema(), "entrega": ENTREGA},
            "required": ["items"],
        },
    },
    {
        "name": "armar_pedido",
        "description": (
            "Prepara el pedido y devuelve el RESUMEN que el cliente debe confirmar. Úsala "
            "cuando el "
            "cliente ya decidió productos, cantidades y si recoge o quiere delivery. Reemplaza el "
            "carrito anterior. Si el cliente quiere cambiar un pedido suyo que aún no pagó, "
            "pasa su "
            "código en `reemplaza_pedido` con la lista completa nueva."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": _item_schema(),
                "entrega": ENTREGA,
                "reemplaza_pedido": {"type": "string"},
            },
            "required": ["items", "entrega"],
        },
    },
    {
        "name": "confirmar_pedido",
        "description": (
            "Crea el pedido armado. Solo funciona si en tu mensaje anterior mostraste el resumen y "
            "el cliente acaba de decir que sí."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "descartar_carrito",
        "description": "El cliente ya no quiere el pedido que estaba armando.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "mis_pedidos",
        "description": (
            "Pedidos de ESTE cliente: código, productos, total, estado del pedido, del pago "
            "(pendiente, por_validar, pagado…) y de la entrega."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "datos_del_negocio",
        "description": "Horario, dirección, ubicación, si hay delivery y dónde se recoge.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "datos_de_pago",
        "description": (
            "Formas de pago, cuentas y QR del negocio. El QR se envía al cliente como imagen."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "politicas",
        "description": "Busca en las políticas del negocio (cambios, garantía, envíos, factura…).",
        "input_schema": {
            "type": "object",
            "properties": {"consulta": {"type": "string"}},
            "required": ["consulta"],
        },
    },
    {
        "name": "cancelar_pedido",
        "description": (
            "Cancela un pedido del cliente que no está pagado. La primera vez solo prepara la "
            "pregunta de confirmación; se cancela cuando el cliente responde que sí y la llamas "
            "otra vez con el mismo código."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"codigo": {"type": "string"}},
            "required": ["codigo"],
        },
    },
    {
        "name": "pedir_devolucion",
        "description": (
            "Abre una solicitud de devolución de un pedido pagado; la revisa una persona."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "codigo": {"type": "string"},
                "motivo": {"type": "string"},
                "items": _item_schema(),
            },
            "required": ["codigo", "motivo"],
        },
    },
    {
        "name": "datos_de_envio",
        "description": (
            "Guarda la dirección, referencia o teléfono que el cliente dio para el delivery de un "
            "pedido ya pagado. Pasa el texto del cliente tal cual."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"texto": {"type": "string"}, "codigo": {"type": "string"}},
            "required": ["texto"],
        },
    },
    {
        "name": "pago_del_envio",
        "description": (
            "Cuando el envío ya está cotizado: el cliente elige pagarlo directo al repartidor "
            "(directo) o a la tienda (tienda)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "modalidad": {"type": "string", "enum": ["directo", "tienda"]},
                "codigo": {"type": "string"},
            },
            "required": ["modalidad"],
        },
    },
    {
        "name": "pasar_a_persona",
        "description": (
            "Deja el caso a una persona del equipo con un resumen. Úsala para mayoreo, descuentos, "
            "reclamos, pagos que el cliente dice haber hecho y no aparecen, o si lo pide."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"resumen": {"type": "string"}, "codigo": {"type": "string"}},
            "required": ["resumen"],
        },
    },
]


@dataclass
class Turno:
    """Lo que necesitan las herramientas en este turno y lo que dejan para el siguiente."""

    arm: OrderSystem
    tenant_id: str
    resource_id: str
    message_id: str
    texto_cliente: str
    carrito: dict[str, Any] | None
    pendiente: dict[str, Any] | None
    resumen_previo: bool
    modelos: Any = None  # para la búsqueda por sentido (vectores)
    usadas: list[str] = field(default_factory=list)
    salidas: list[str] = field(default_factory=list)
    resumen_nuevo: str = ""
    pedido_creado: str = ""
    carrito_descartado: bool = False
    pasar_a_persona: bool = False
    imagen: dict[str, Any] | None = None
    nota_memoria: dict[str, str] = field(default_factory=dict)

    def _paso(self, nombre: str) -> str:
        return f"{nombre}:{len(self.usadas)}"


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _items(raw: Any) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for item in raw or []:
        pid = str(item.get("producto_id") or "").strip().upper()
        qty = int(item.get("cantidad") or 0)
        if pid and 0 < qty <= 999:
            out.append((pid, qty))
    return out


def _producto(p: Any, *, detalle: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": p.id,
        "nombre": p.nombre,
        "categoria": p.categoria,
        "precio_bs": p.precio_bs,
        "stock": int(p.stock),
    }
    if detalle:
        data["descripcion"] = p.descripcion
        if p.marca:
            data["marca"] = p.marca
        if p.atributos:
            data["atributos"] = p.atributos
        if p.precio_mayoreo_desde_unidades:
            data["mayoreo_desde_unidades"] = int(p.precio_mayoreo_desde_unidades)
    return data


async def _catalogo(t: Turno) -> dict[str, Any]:
    productos = await t.arm.search_catalog(tenant_id=t.tenant_id, query=None)
    return {p.id: p for p in productos}


async def _lineas(t: Turno, items: list[tuple[str, int]]) -> tuple[list[dict[str, Any]], str]:
    """Líneas con nombre y precio del sistema; error si un id no existe o no alcanza el stock."""
    catalogo = await _catalogo(t)
    lineas: list[dict[str, Any]] = []
    for pid, qty in items:
        p = catalogo.get(pid)
        if p is None:
            return [], f"No existe el producto {pid}. Búscalo con ver_catalogo."
        if p.stock < qty:
            return [], f"De {p.nombre} solo hay {int(p.stock)} en stock."
        lineas.append({"id": p.id, "nombre": p.nombre, "cantidad": qty, "precio": p.precio_bs})
    return lineas, ""


def _resumen(lineas: list[dict[str, Any]], entrega: str, total: float, por_cotizar: bool) -> str:
    filas = "\n".join(
        f"- {ln['cantidad']} × {ln['nombre']} (Bs {ln['precio']:.2f} c/u)" for ln in lineas
    )
    if entrega == "delivery":
        pie = (
            f"Subtotal de productos: Bs {total:.2f}. El costo del delivery se cotiza después "
            "de validar el pago."
            if por_cotizar
            else f"Total con delivery: Bs {total:.2f}."
        )
    else:
        pie = f"Total para recojo en tienda: Bs {total:.2f}."
    return f"Resumen de su pedido:\n{filas}\n{pie}\n¿Confirma el pedido? Responda sí o no."


async def ejecutar(t: Turno, nombre: str, entrada: dict[str, Any]) -> str:
    """Corre una herramienta y devuelve el texto que verá Claude."""
    t.usadas.append(nombre)
    try:
        salida = await _ejecutar(t, nombre, entrada)
    except ArmUnavailableError:
        salida = {"error": "El sistema del negocio no responde. Dilo y ofrece pasar a una persona."}
    except ArmApiError as exc:
        salida = {"error": f"El sistema rechazó la operación: {str(exc)[:200]}"}
    texto = salida if isinstance(salida, str) else _json(salida)
    t.salidas.append(texto)
    return texto


async def _ejecutar(t: Turno, nombre: str, e: dict[str, Any]) -> Any:
    if nombre == "ver_catalogo":
        productos = await t.arm.search_catalog(tenant_id=t.tenant_id, query=None)
        if len(productos) > catalogo.NOMBRES_EN_MAPA:
            return {"mapa": catalogo.mapa(productos), "nota": "Usa ver_categoria."}
        return [_producto(p, detalle=False) for p in productos]

    if nombre == "ver_categoria":
        productos = await t.arm.search_catalog(tenant_id=t.tenant_id, query=None)
        grupos = catalogo.por_categoria(productos)
        pedida = str(e.get("categoria") or "").strip().lower()
        clave = next((c for c in grupos if c == pedida), None) or next(
            (c for c in grupos if pedida and (pedida in c or c in pedida)), None
        )
        if clave is None:
            return {"error": "No existe esa categoría.", "categorias": list(grupos)}
        pagina = max(1, int(e.get("pagina") or 1))
        lista = grupos[clave]
        trozo = lista[(pagina - 1) * catalogo.POR_CATEGORIA : pagina * catalogo.POR_CATEGORIA]
        return {
            "categoria": clave,
            "total": len(lista),
            "pagina": pagina,
            "productos": [_producto(p, detalle=False) for p in trozo],
        }

    if nombre == "buscar_productos":
        productos = await catalogo.buscar(
            t.arm, t.modelos, t.tenant_id, str(e.get("consulta") or "")[:120]
        )
        if not productos:
            return {"resultado": "Sin coincidencias. Prueba ver_catalogo."}
        return [_producto(p, detalle=True) for p in productos[:MAX_BUSQUEDA]]

    if nombre == "cotizar":
        items = _items(e.get("items"))
        if not items:
            return {"error": "Faltan productos."}
        lineas, error = await _lineas(t, items)
        if error:
            return {"error": error}
        entrega: Literal["recojo", "delivery"] = (
            "delivery" if e.get("entrega") == "delivery" else "recojo"
        )
        cot = (
            await t.arm.quote_cart(tenant_id=t.tenant_id, items=items, delivery_type=entrega)
        ).root
        return {
            "lineas": [
                {**ln, "subtotal": round(ln["precio"] * ln["cantidad"], 2)} for ln in lineas
            ],
            "subtotal_bs": cot.subtotal_bs,
            "envio_bs": cot.envio_bs,
            "total_bs": cot.total_bs,
            "envio_por_cotizar": cot.envioPorCotizar,
            "nota": (
                "Este total es solo de productos. El delivery lo cotiza una empresa externa "
                "después del pago: nunca digas que el envío es gratis o no cuesta."
            ),
        }

    if nombre == "armar_pedido":
        items = _items(e.get("items"))
        if not items:
            return {"error": "Faltan productos."}
        lineas, error = await _lineas(t, items)
        if error:
            return {"error": error}
        entrega = "delivery" if e.get("entrega") == "delivery" else "recojo"
        cot = (
            await t.arm.quote_cart(tenant_id=t.tenant_id, items=items, delivery_type=entrega)
        ).root
        t.carrito = {"lineas": lineas, "entrega": entrega, "total_bs": cot.total_bs}
        # Un resumen nuevo hay que mostrarlo antes de poder confirmarlo.
        t.resumen_previo = False
        if reemplaza := str(e.get("reemplaza_pedido") or "").strip().upper():
            t.carrito["reemplaza"] = reemplaza
        t.resumen_nuevo = _resumen(lineas, entrega, cot.total_bs, cot.envioPorCotizar)
        t.pendiente = None
        return {
            "resumen": t.resumen_nuevo,
            "nota": "El resumen se le mostrará al cliente tal cual. Pide que confirme.",
        }

    if nombre == "confirmar_pedido":
        if not t.carrito or not t.carrito.get("lineas"):
            return {"error": "No hay pedido armado. Usa armar_pedido primero."}
        if not t.resumen_previo:
            return {"error": "El cliente aún no vio el resumen. Usa armar_pedido y espera su sí."}
        if not dijo_que_si(t.texto_cliente):
            return {"error": "El cliente no confirmó con un sí claro. Pregúntale si confirma."}
        items = [(ln["id"], int(ln["cantidad"])) for ln in t.carrito["lineas"]]
        previo = t.carrito.get("reemplaza")
        creado = await t.arm.create_order(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            items=items,
            delivery_type="delivery" if t.carrito.get("entrega") == "delivery" else "recojo",
            kapso_message_id=t.message_id,
            step=t._paso("crear_pedido"),
            reemplazar=[str(previo)] if previo else None,
        )
        t.pedido_creado = creado.codigo
        t.carrito = None
        hecho = ", ".join(f"{int(i.cantidad)} × {i.nombre}" for i in creado.items)
        t.nota_memoria["ultimo_pedido"] = f"{creado.codigo}: {hecho}"
        return {
            "codigo": creado.codigo,
            "total_bs": creado.total_bs,
            "entrega": creado.tipoEntrega,
            "envio_por_cotizar": bool(creado.envioPorCotizar),
            "siguiente_paso": (
                "Queda pendiente de pago: el cliente paga por QR o transferencia "
                "(datos_de_pago) y envía la foto del comprobante; una persona lo valida."
            ),
        }

    if nombre == "descartar_carrito":
        t.carrito = None
        t.carrito_descartado = True
        return {"ok": True}

    if nombre == "mis_pedidos":
        pedidos = await t.arm.get_customer_order(tenant_id=t.tenant_id, resource_id=t.resource_id)
        if not pedidos:
            return {"pedidos": [], "nota": "Este cliente no tiene pedidos."}
        return {
            "pedidos": [
                {
                    "codigo": p.codigo,
                    "productos": [f"{int(i.cantidad)} × {i.nombre}" for i in p.items],
                    "total_bs": p.total_bs,
                    "pedido": p.pedidoEstado,
                    "pago": p.pagoEstado,
                    "situacion": p.situacion,
                    "entrega": p.tipoEntrega,
                    "estado_entrega": p.entrega,
                    "delivery": p.delivery.model_dump() if p.delivery else None,
                }
                for p in pedidos[-8:]
            ],
            "nota": (
                "pago por_validar = el comprobante llegó y una persona lo está revisando. "
                "Nunca digas que un pago está confirmado si no dice pagado."
            ),
        }

    if nombre == "datos_del_negocio":
        info = await t.arm.get_business_info(tenant_id=t.tenant_id)
        return {
            "nombre": info.nombre,
            "horario": info.horarioTexto,
            "direccion": info.direccion,
            "ubicacion": info.ubicacionLink,
            "delivery": info.delivery,
            "recojo_direccion": info.recojoDireccion,
            "recojo_horario": info.recojoHorario,
            "delivery_regla": (
                "El delivery lo hace una empresa externa y se cotiza después del pago."
            ),
        }

    if nombre == "datos_de_pago":
        info = await t.arm.get_business_info(tenant_id=t.tenant_id)
        if info.qr is not None:
            t.imagen = {"image_base64": info.qr.base64, "mime_type": info.qr.mime}
        return {
            "metodos": [m.model_dump() for m in info.metodosPago],
            "qr": "se envía como imagen" if info.qr else "no hay QR cargado",
            "nota": "Tras pagar, el cliente envía la foto del comprobante; una persona lo valida.",
        }

    if nombre == "politicas":
        hallazgos = await t.arm.search_policies(
            tenant_id=t.tenant_id, query=str(e.get("consulta") or "")[:200], k=3
        )
        if not hallazgos:
            return {"resultado": "No hay una política sobre eso. Dilo y ofrece una persona."}
        return [{"titulo": h.titulo, "texto": h.texto} for h in hallazgos]

    if nombre == "cancelar_pedido":
        codigo = str(e.get("codigo") or "").strip().upper()
        esperado = (t.pendiente or {}).get("cancelar")
        if esperado != codigo or not dijo_que_si(t.texto_cliente):
            t.pendiente = {"cancelar": codigo}
            return {
                "pregunta": f"¿Confirma que quiere cancelar el pedido {codigo}? Responda sí o no.",
                "nota": "No se canceló nada todavía. Haz esa pregunta y espera su respuesta.",
            }
        t.pendiente = None
        cancelado = await t.arm.cancel_order(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            order_code=codigo,
            kapso_message_id=t.message_id,
            step=t._paso("cancelar_pedido"),
        )
        return cancelado.model_dump()

    if nombre == "pedir_devolucion":
        devolucion = await t.arm.request_return(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            order_code=str(e.get("codigo") or "").strip().upper(),
            motivo=str(e.get("motivo") or "")[:300],
            items=_items(e.get("items")),
            kapso_message_id=t.message_id,
            step=t._paso("solicitar_devolucion"),
        )
        return devolucion.model_dump()

    if nombre == "datos_de_envio":
        envio = await t.arm.register_delivery_data(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            texto=str(e.get("texto") or "")[:500],
            kapso_message_id=t.message_id,
            pedido_codigo=str(e.get("codigo") or "").strip().upper() or None,
            step=t._paso("registrar_datos_delivery"),
        )
        return envio.model_dump()

    if nombre == "pago_del_envio":
        modalidad: Literal["directo", "tienda"] = (
            "directo" if e.get("modalidad") == "directo" else "tienda"
        )
        pago_envio = await t.arm.choose_shipping_payment(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            modalidad=modalidad,
            kapso_message_id=t.message_id,
            pedido_codigo=str(e.get("codigo") or "").strip().upper() or None,
            step=t._paso("elegir_pago_envio"),
        )
        return pago_envio.model_dump()

    if nombre == "pasar_a_persona":
        await t.arm.request_human(
            tenant_id=t.tenant_id,
            resource_id=t.resource_id,
            resumen=str(e.get("resumen") or "El cliente pide una persona")[:600],
            kapso_message_id=t.message_id,
            pedido_codigo=str(e.get("codigo") or "").strip().upper() or None,
        )
        t.pasar_a_persona = True
        return {"ok": True, "nota": "Avisa que una persona del equipo continúa la atención."}

    return {"error": f"Herramienta desconocida: {nombre}"}
