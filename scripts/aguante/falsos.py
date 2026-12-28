"""Claude, Kapso y ARM físico de mentira (puerto 8200) para simulacros de aguante y caídas.

Cada cliente tiene una palabra propia derivada de su teléfono. Claude la repite en cada respuesta y
se registra un «cruce» si la palabra de un cliente aparece en la charla de otro.
Soporta tanto carga simple como el flujo completo de compra (armar_pedido -> confirmar_pedido).
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

app = FastAPI()
MODO: dict[str, Any] = {
    "ia": "ok",
    "kapso": "ok",
    "arm": "ok",
    "ia_seg": [0.03, 0.08],
    "kapso_seg": 0.01,
}
SALIENTES: list[dict[str, Any]] = []
CRUCES: list[str] = []
PEDIDOS: dict[str, list[dict[str, Any]]] = {}
IDEMP_PEDIDOS: dict[str, dict[str, Any]] = {}
CUENTA = {"ia": 0, "ia_a_la_vez": 0, "ia_max": 0, "ia_fallas": 0, "arm_fallas": 0}
ENTRANTES: list[dict[str, Any]] = []
PALABRA = re.compile(r"\bkq[a-j]{8}\b")

CATALOGO = [
    {
        "id": "PL-001",
        "nombre": "Plancha a vapor 2200W",
        "categoria": "Hogar",
        "precio_bs": 180.0,
        "stock": 500,
        "descripcion": "Plancha a vapor con base cerámica.",
        "marca": "Andina",
        "precio_mayoreo_desde_unidades": 0,
        "atributos": {},
    },
    {
        "id": "LI-002",
        "nombre": "Licuadora 1.5 litros",
        "categoria": "Cocina",
        "precio_bs": 250.0,
        "stock": 500,
        "descripcion": "Vaso de vidrio 1.5 litros, 600W.",
        "marca": "Andina",
        "precio_mayoreo_desde_unidades": 0,
        "atributos": {},
    },
]


def palabra(telefono: str) -> str:
    return "kq" + "".join("abcdefghij"[int(d)] for d in telefono[-8:])


async def _falla(que: str) -> Response | None:
    modo = str(MODO.get(que, "ok"))
    if modo == "cuelga":
        await asyncio.sleep(3600)
    if modo == "lento":
        await asyncio.sleep(12)
    if modo.isdigit():
        if que == "ia":
            CUENTA["ia_fallas"] += 1
        elif que == "arm":
            CUENTA["arm_fallas"] += 1
        return JSONResponse({"error": {"type": "api_error", "message": "caído"}}, int(modo))
    return None


def _ultimo_mensaje_usuario(cuerpo: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Devuelve (último texto real del cliente, resultados de herramientas del último turno)."""
    msgs = cuerpo.get("messages") or []
    tool_results: list[dict[str, Any]] = []
    if msgs and msgs[-1].get("role") == "user" and isinstance(msgs[-1].get("content"), list):
        tool_results = [
            b for b in msgs[-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
    textos: list[str] = []
    for m in msgs:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            textos.append(c)
        elif isinstance(c, list):
            txt = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("text"))
            if txt:
                textos.append(txt)
    return (textos[-1] if textos else ""), tool_results


def _respuesta_claude(model: Any, content: list[dict[str, Any]], stop_reason: str) -> JSONResponse:
    return JSONResponse(
        {
            "id": f"msg_{uuid.uuid4().hex}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        }
    )


# --- Claude falso ---


@app.post("/v1/messages")
async def claude(request: Request) -> Response:
    cuerpo = await request.json()
    crudo = json.dumps(cuerpo, ensure_ascii=False).lower()
    vistas = set(PALABRA.findall(crudo))
    if len(vistas) > 1:
        CRUCES.append(f"IA recibió {sorted(vistas)} juntas")
    if MODO["ia"] == "principal" and "haiku" in str(cuerpo.get("model")):
        return JSONResponse({"error": {"type": "api_error", "message": "caído"}}, 503)
    if falla := await _falla("ia"):
        return falla
    ping = cuerpo.get("max_tokens") == 1
    if not ping:
        CUENTA["ia"] += 1
        CUENTA["ia_a_la_vez"] += 1
        CUENTA["ia_max"] = max(CUENTA["ia_max"], CUENTA["ia_a_la_vez"])
        try:
            await asyncio.sleep(random.uniform(*MODO["ia_seg"]))
        finally:
            CUENTA["ia_a_la_vez"] -= 1

    model = cuerpo.get("model")
    if ping:
        return _respuesta_claude(model, [{"type": "text", "text": "ok"}], "end_turn")

    dicho, tool_results = _ultimo_mensaje_usuario(cuerpo)
    dicho_low = dicho.lower()
    mia = next(iter(vistas), "")

    # Si venimos de un tool_result, respondemos con texto limpio sin volver a llamar herramientas.
    if tool_results:
        ultimo_res = str(tool_results[-1].get("content") or "")
        if '"error"' in ultimo_res:
            return _respuesta_claude(
                model,
                [
                    {
                        "type": "text",
                        "text": (
                            f"Disculpe {mia}, el sistema del negocio no respondió ahora. "
                            "¿Intenta de nuevo en un momento?"
                        ),
                    }
                ],
                "end_turn",
            )
        m_cod = re.search(r"\bP-\d+\b", ultimo_res)
        if m_cod:
            return _respuesta_claude(
                model,
                [
                    {
                        "type": "text",
                        "text": f"Listo {mia}, su pedido {m_cod.group(0)} quedó creado.",
                    }
                ],
                "end_turn",
            )
        return _respuesta_claude(
            model,
            [{"type": "text", "text": f"Perfecto {mia}, ¿confirma su pedido?"}],
            "end_turn",
        )

    # Flujo de compra completo (2 turnos con herramientas reales contra el ARM falso):
    if "confirmo" in dicho_low:
        return _respuesta_claude(
            model,
            [
                {
                    "type": "tool_use",
                    "id": f"tu_{uuid.uuid4().hex[:8]}",
                    "name": "confirmar_pedido",
                    "input": {},
                }
            ],
            "tool_use",
        )
    if "rojas" in dicho_low and "recojo" in dicho_low:
        nombre = f"{mia.capitalize()} Rojas" if mia else "Ana Rojas"
        return _respuesta_claude(
            model,
            [
                {
                    "type": "tool_use",
                    "id": f"tu_{uuid.uuid4().hex[:8]}",
                    "name": "armar_pedido",
                    "input": {
                        "items": [{"producto_id": "PL-001", "cantidad": 1}],
                        "entrega": "recojo",
                        "nombre": nombre,
                    },
                }
            ],
            "tool_use",
        )

    texto = f"Hola {mia}, respuesta {uuid.uuid4().hex[:6]}. ¿Qué producto busca?"
    return _respuesta_claude(model, [{"type": "text", "text": texto}], "end_turn")


# --- Kapso falso ---


@app.post("/meta/whatsapp/{version}/{numero}/messages")
async def enviar(request: Request) -> Response:
    cuerpo = await request.json()
    if falla := await _falla("kapso"):
        return falla
    await asyncio.sleep(MODO["kapso_seg"])
    if cuerpo.get("status") == "read":
        return JSONResponse({"success": True})
    crudo, para = json.dumps(cuerpo, ensure_ascii=False).lower(), str(cuerpo.get("to"))
    if ajenas := set(PALABRA.findall(crudo)) - {palabra(para)}:
        CRUCES.append(f"a {para} le llegó algo de {sorted(ajenas)}")
    wamid = f"wamid.{uuid.uuid4().hex}"
    SALIENTES.append(
        {
            "en": time.time(),
            "para": para,
            "tipo": cuerpo.get("type"),
            "id": wamid,
            "texto": re.sub(r"\s+", " ", _dicho(cuerpo)),
        }
    )
    return JSONResponse({"messages": [{"id": wamid}]})


def _dicho(c: dict[str, Any]) -> str:
    tipo = c.get("type", "")
    p = c.get(tipo) or {}
    return str(
        p.get("body")
        if isinstance(p.get("body"), str)
        else (p.get("body") or {}).get("text") or p.get("caption") or ""
    )


@app.post("/meta/whatsapp/{version}/{numero}/media")
async def subir(request: Request) -> Response:
    await request.body()
    if falla := await _falla("kapso"):
        return falla
    return JSONResponse({"id": f"medio{uuid.uuid4().hex[:8]}"})


@app.get("/meta/whatsapp/{version}/{numero}/messages")
async def historial(direction: str = "inbound") -> Response:
    if falla := await _falla("kapso"):
        return falla
    return JSONResponse({"data": ENTRANTES if direction == "inbound" else [], "paging": {}})


# --- ARM físico falso (/api/arm/v1/<operacion>, todas POST como en client.py) ---


@app.post("/api/arm/v1/informacionNegocio")
async def arm_info() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse(
        {
            "nombre": "Casa Electro Prueba",
            "rubro": "electrodomésticos",
            "delivery": True,
            "direccion": "Av. Principal 123",
            "ubicacionLink": "",
            "horarioTexto": "Lun-Sab 8:00-20:00",
            "recojoDireccion": "Av. Principal 123",
            "recojoHorario": "Lun-Sab 8:00-20:00",
            "metodosPago": [{"tipo": "qr", "nombre": "QR BNB", "detalle": "QR bancario"}],
            "qr": None,
        }
    )


@app.post("/api/arm/v1/buscarProductos")
async def arm_buscar_productos() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse({"productos": CATALOGO})


@app.post("/api/arm/v1/consultarOfertas")
async def arm_buscar_ofertas() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse({"ofertas": []})


@app.post("/api/arm/v1/cotizarCarrito")
async def arm_cotizar(request: Request) -> Response:
    if falla := await _falla("arm"):
        return falla
    body = await request.json()
    precios = {p["id"]: p["precio_bs"] for p in CATALOGO}
    total = sum(
        precios.get(i.get("productoId") or i.get("producto_id"), 100.0) * int(i["cantidad"])
        for i in body.get("items") or []
    )
    return JSONResponse(
        {
            "ok": True,
            "subtotal_bs": total,
            "envio_bs": 0,
            "total_bs": total,
            "zona": None,
            "moneda": "BOB",
            "envioPorCotizar": body.get("tipoEntrega") == "delivery",
        }
    )


@app.post("/api/arm/v1/estadoDePedido")
async def arm_consultar_pedido(request: Request) -> Response:
    if falla := await _falla("arm"):
        return falla
    body = await request.json()
    rid = str(body.get("resourceId") or "")
    return JSONResponse({"pedidos": PEDIDOS.get(rid, [])})


@app.post("/api/arm/v1/crearPedido")
async def arm_crear_pedido(request: Request) -> Response:
    if falla := await _falla("arm"):
        return falla
    body = await request.json()
    idem = str(request.headers.get("Idempotency-Key") or uuid.uuid4().hex)
    if idem in IDEMP_PEDIDOS:
        return JSONResponse(IDEMP_PEDIDOS[idem])
    rid = str(body.get("resourceId") or "")
    codigo = f"P-{1000 + len(IDEMP_PEDIDOS)}"
    resp = {
        "ok": True,
        "codigo": codigo,
        "subtotal_bs": 180.0,
        "envio_bs": 0.0,
        "total_bs": 180.0,
        "envioPorCotizar": False,
        "metodosPago": [{"tipo": "qr", "nombre": "QR BNB", "detalle": "QR bancario"}],
        "qr": None,
    }
    IDEMP_PEDIDOS[idem] = resp
    PEDIDOS.setdefault(rid, []).append(
        {
            "codigo": codigo,
            "estado": "creado",
            "pedidoEstado": "creado",
            "situacion": "Pendiente de pago",
            "pagoEstado": "pendiente",
            "tipoEntrega": "recojo",
            "zona": None,
            "entrega": "por_preparar",
            "total_bs": 180.0,
            "items": [
                {
                    "productoId": "PL-001",
                    "nombre": "Plancha a vapor 2200W",
                    "cantidad": 1,
                    "precio_unitario_bs": 180.0,
                }
            ],
        }
    )
    return JSONResponse(resp)


@app.post("/api/arm/v1/registrarComprobante")
async def arm_comprobante() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse(
        {
            "ok": True,
            "comprobanteId": 1,
            "pedidoCodigo": "P-1000",
            "totalBs": 180.0,
            "montoLeidoBs": 180.0,
            "validaciones": {
                "legible": True,
                "monto_ok": True,
                "destinatario_ok": True,
                "operacion_nueva": True,
                "fecha_ok": True,
            },
            "concepto": "pedido",
            "estado": "por_validar",
        }
    )


@app.post("/api/arm/v1/pedirPersona")
async def arm_persona() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse({"ok": True, "tareaId": 1})


@app.post("/api/arm/v1/avisarConversacion")
async def arm_resumen_conv() -> Response:
    if falla := await _falla("arm"):
        return falla
    return JSONResponse({"ok": True})


# --- Control de simulacro ---


@app.post("/_modo")
async def modo(cambios: dict[str, Any]) -> dict[str, Any]:
    MODO.update(cambios)
    return MODO


@app.post("/_recibido")
async def recibido(mensaje: dict[str, Any]) -> int:
    ENTRANTES.append(mensaje)
    return len(ENTRANTES)


@app.post("/_reset")
async def reset() -> dict[str, bool]:
    SALIENTES.clear()
    CRUCES.clear()
    ENTRANTES.clear()
    PEDIDOS.clear()
    IDEMP_PEDIDOS.clear()
    for k in CUENTA:
        CUENTA[k] = 0
    return {"ok": True}


@app.get("/_registro")
async def registro() -> dict[str, Any]:
    return {
        "salientes": SALIENTES,
        "cruces": CRUCES,
        "cuenta": CUENTA,
        "pedidos_por_cliente": {k: [p["codigo"] for p in v] for k, v in PEDIDOS.items()},
        "pedidos_totales": sum(len(v) for v in PEDIDOS.values()),
    }
