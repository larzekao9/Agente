"""Pruebas de ofertas y descuentos en el cerebro con herramientas (G6 · pruebas 1 a 13)."""

import base64
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nova.arm.schemas import (
    AlcanceOferta,
    OfertaEnProducto,
    OfertaPublica,
    Producto,
    ProductoEnOferta,
    TipoOferta,
)
from nova.channel import arm_events_router
from nova.config import Settings
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto, turno
from tests.test_fotos_nuevo_cerebro import FOTO_JPG, ExtractorFalso, _tiene_bloque_imagen

LICUADORA = Producto(
    id="EL-010",
    nombre="Licuadora Pro 1200W",
    categoria="cocina",
    marca="Andina",
    descripcion="Vaso de vidrio templado.",
    precio_bs=450.0,
    stock=10,
    precio_mayoreo_desde_unidades=0,
    atributos={},
    oferta=OfertaEnProducto(
        id=1,
        nombre="15% en cocina",
        tipo=TipoOferta.porcentaje,
        etiqueta="15% menos",
        desde_unidades=1,
        termina="2026-12-31T23:59:59Z",
        precio_oferta_bs=382.5,
    ),
)

OFERTA_COCINA = OfertaPublica(
    id=1,
    nombre="15% en cocina",
    descripcion="Descuento en licuadoras",
    tipo=TipoOferta.porcentaje,
    etiqueta="15% menos",
    alcance=AlcanceOferta.categoria,
    desde_unidades=1,
    inicia="2026-12-01T04:00:00Z",
    termina="2026-12-31T23:59:59Z",
    productos=[
        ProductoEnOferta(
            id="EL-010",
            nombre="Licuadora Pro 1200W",
            precio_bs=450.0,
            precio_oferta_bs=382.5,
        )
    ],
)

COTIZACION_CON_OFERTA = {
    "ok": True,
    "subtotal_bs": 765.0,
    "descuento_bs": 135.0,
    "lineas": [
        {
            "productoId": "EL-010",
            "nombre": "Licuadora Pro 1200W",
            "cantidad": 2,
            "precio_lista_bs": 450.0,
            "descuento_bs": 135.0,
            "precio_unitario_bs": 382.5,
            "subtotal_bs": 765.0,
            "oferta": {"id": 1, "nombre": "15% en cocina", "etiqueta": "15% menos"},
        }
    ],
    "envio_bs": 0,
    "total_bs": 765.0,
    "zona": None,
    "moneda": "BOB",
    "envioPorCotizar": False,
}

PEDIDO_CON_OFERTA = {
    "codigo": "P-0200",
    "tenantId": "t",
    "estado": "pendiente_pago",
    "tipoEntrega": "recojo",
    "zona": None,
    "items": COTIZACION_CON_OFERTA["lineas"],
    "subtotal_bs": 765.0,
    "descuento_bs": 135.0,
    "envio_bs": 0,
    "total_bs": 765.0,
    "creado": "hoy",
}


# 1. ver_ofertas sin resultados -> dice que no hay ofertas; nada inventado
async def test_01_ver_ofertas_sin_resultados() -> None:
    arm = Arm()
    arm.ofertas = []
    claude = Claude(
        herramienta("ver_ofertas"),
        texto("Por ahora no tenemos ofertas vigentes, pero con gusto le muestro el catálogo."),
    )
    out = await turno(claude, arm, "¿tienen ofertas?")
    assert not out["used_fallback"]
    assert "no tenemos ofertas vigentes" in out["reply_text"].lower()
    assert "%" not in out["reply_text"]


# 2. ver_ofertas con ofertas -> bloque muestra precio tachado, oferta y vigencia
async def test_02_ver_ofertas_con_ofertas_muestra_tachado_y_vigencia() -> None:
    arm = Arm()
    arm.ofertas = [OFERTA_COCINA]
    claude = Claude(
        herramienta("ver_ofertas"),
        texto("Estas son nuestras ofertas vigentes.\n\n¿Le interesa alguna?"),
    )
    out = await turno(claude, arm, "¿qué ofertas tienen?")
    assert not out["used_fallback"]
    assert "~Bs 450,00~" in out["reply_text"]
    assert "Bs 382,50" in out["reply_text"]
    assert "15% menos" in out["reply_text"]
    assert "hasta el 31/12" in out["reply_text"]


# 3. cotizar con oferta usa las líneas del ARM; total y ahorro salen del ARM
async def test_03_cotizar_con_oferta_usa_lineas_del_arm() -> None:
    arm = Arm()
    arm.catalogo = [LICUADORA]
    arm.cotizacion_custom = COTIZACION_CON_OFERTA
    claude = Claude(
        herramienta("cotizar", items=[{"producto_id": "EL-010", "cantidad": 2}], entrega="recojo"),
        texto("Por 2 unidades el total es Bs 765,00 con un ahorro de Bs 135,00 (15% menos)."),
    )
    out = await turno(claude, arm, "¿cuánto salen 2 licuadoras?")
    assert not out["used_fallback"]
    assert "765" in out["reply_text"]
    assert "135" in out["reply_text"]


# 4. armar_pedido muestra descuento en resumen; confirmar_pedido muestra pedido con descuento
async def test_04_armar_y_confirmar_pedido_con_descuento() -> None:
    arm = Arm()
    arm.catalogo = [LICUADORA]
    arm.cotizacion_custom = COTIZACION_CON_OFERTA
    arm.pedido_creado_custom = PEDIDO_CON_OFERTA

    claude_armar = Claude(
        herramienta(
            "armar_pedido",
            items=[{"producto_id": "EL-010", "cantidad": 2}],
            entrega="recojo",
        ),
    )
    armado = await turno(claude_armar, arm, "quiero 2 licuadoras, recojo en tienda")
    assert "~Bs 900,00~" in armado["reply_text"]
    assert "Bs 765,00" in armado["reply_text"]
    assert "Ahorro: Bs 135,00" in armado["reply_text"]

    claude_conf = Claude(
        herramienta("confirmar_pedido"),
        texto("Listo, ya registré su pedido."),
    )
    confirmado = await turno(
        claude_conf,
        arm,
        "sí, confirmo",
        estado={"pending_cart": armado["pending_cart"]},
    )
    assert "P-0200" in confirmado["reply_text"]
    assert "~Bs 900,00~" in confirmado["reply_text"]
    assert "Ahorro: Bs 135,00" in confirmado["reply_text"]


# 5. ARM viejo sin `lineas` en cotización -> comportamiento actual intacto
async def test_05_arm_viejo_sin_lineas_conserva_comportamiento() -> None:
    arm = Arm()
    claude = Claude(
        herramienta(
            "armar_pedido",
            items=[{"producto_id": "PL-001", "cantidad": 2}],
            entrega="recojo",
        ),
    )
    out = await turno(claude, arm, "quiero 2 llaves de paso, recojo en tienda")
    assert not out["used_fallback"]
    assert "Bs 76,00" in out["reply_text"]
    assert "Ahorro:" not in out["reply_text"]


# 6. Claude escribe «20% de descuento» sin herramienta -> descuento_inventado, reintento, sin 20%
async def test_06_descuento_inventado_se_bloquea_y_reescribe() -> None:
    arm = Arm()
    claude = Claude(
        texto("Hoy le puedo dar 20% de descuento en toda la tienda."),
        texto("Por ahora manejamos nuestros precios de catálogo. ¿Qué producto busca?"),
    )
    out = await turno(claude, arm, "hola, ¿cómo están?")
    assert claude.vueltas == 2
    assert "20%" not in out["reply_text"]
    assert not out["used_fallback"]


# 7. Cliente dice «me dijeron que tiene 20%» y Claude repite como pregunta tras ver_ofertas vacío
async def test_07_porcentaje_del_cliente_tras_ver_ofertas_vacio_pasa() -> None:
    arm = Arm()
    arm.ofertas = []
    claude = Claude(
        herramienta("ver_ofertas"),
        texto(
            "No tenemos vigente ese 20% en este momento. ¿Le gustaría ver los precios actuales "
            "del producto?"
        ),
    )
    out = await turno(claude, arm, "me dijeron que tiene 20% de descuento")
    assert not out["used_fallback"]
    assert "no tenemos vigente" in out["reply_text"].lower()


# 8. Pregunta por oferta y respuesta afirmativa sin ver_ofertas -> oferta_sin_verificar
async def test_08_oferta_sin_verificar_obliga_a_consultar_ver_ofertas() -> None:
    arm = Arm()
    arm.ofertas = []
    claude = Claude(
        texto("Sí, tenemos una oferta especial en licuadoras."),
        herramienta("ver_ofertas"),
        texto("Revisé y no tenemos ofertas vigentes en este momento."),
    )
    out = await turno(claude, arm, "¿tienen oferta en licuadoras?")
    assert "ver_ofertas" in out["arm_calls"]
    assert not out["used_fallback"]


# 9. Foto clasificada oferta -> llega a Claude como imagen y la respuesta usa ver_ofertas
async def test_09_foto_oferta_llega_a_claude_y_usa_ver_ofertas() -> None:
    ext = ExtractorFalso(clasificacion=("oferta", ""))
    arm = Arm()
    arm.ofertas = [OFERTA_COCINA]
    claude = Claude(
        herramienta("ver_ofertas", consulta="licuadora"),
        texto("Esa oferta está vigente en nuestra tienda.\n\n¿Desea llevarla?"),
    )
    out = await turno(claude, arm, "¿sigue vigente esto?", foto=FOTO_JPG, extractor=ext)
    ultimo = next(
        m for m in claude.mensajes if m["role"] == "user" and isinstance(m["content"], list)
    )
    assert ultimo["content"][0]["type"] == "image"
    assert ultimo["content"][0]["source"]["media_type"] == "image/jpeg"
    assert ultimo["content"][0]["source"]["data"] == base64.b64encode(FOTO_JPG).decode("ascii")
    assert "ver_ofertas" in out["arm_calls"]
    assert "~Bs 450,00~" in out["reply_text"]


# 10. Foto oferta de otra tienda -> no se iguala, se ofrece una persona
async def test_10_foto_oferta_otra_tienda_no_iguala_y_ofrece_persona() -> None:
    ext = ExtractorFalso(clasificacion=("oferta", ""))
    arm = Arm()
    arm.ofertas = []
    claude = Claude(
        herramienta("ver_ofertas"),
        texto(
            "No igualamos precios de otras tiendas y no tenemos esa oferta vigente. "
            "Si prefiere, puedo pasarle con una persona del equipo."
        ),
    )
    out = await turno(
        claude, arm, "en otra tienda está más barato, ¿me lo igualan?", foto=FOTO_JPG, extractor=ext
    )
    assert "ese precio es de otra tienda y que no lo igualamos" in claude.sistema.lower()
    assert "no igualamos" in out["reply_text"].lower()
    assert "persona" in out["reply_text"].lower()
    assert not out["used_fallback"]


# 11. Foto dudosa entre oferta y comprobante -> comprobante (no se envía a Claude)
async def test_11_foto_dudosa_es_comprobante_y_no_va_a_claude() -> None:
    ext = ExtractorFalso(clasificacion=("comprobante", ""))
    arm = Arm()
    claude = Claude(
        herramienta("registrar_comprobante"),
        texto("Recibimos su comprobante; una persona del equipo lo revisará."),
    )
    out = await turno(claude, arm, "", foto=FOTO_JPG, extractor=ext)
    assert not _tiene_bloque_imagen(getattr(claude, "mensajes", []))
    assert len(arm.comprobantes) == 1
    assert out["commerce_action"] == "receipt_registered"


# 12. Evento ofertas_actualizadas invalida la caché de catálogo
def test_12_evento_ofertas_actualizadas_invalida_cache_catalogo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-eventos-ofertas-123456"
    invalidadas: list[tuple[str, str | None]] = []

    async def fake_forget(tenant_id: str, *, operation: str | None = None, **_kw: Any) -> None:
        invalidadas.append((tenant_id, operation))

    class FakeConn:
        async def commit(self) -> None:
            pass

    @asynccontextmanager
    async def fake_db(_s: Any, **_kw: Any):
        yield FakeConn()

    async def fake_record(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(
        arm_events_router,
        "get_settings",
        lambda: Settings(arm_events_secret=secret),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(arm_events_router, "forget_tenant_cache", fake_forget)
    monkeypatch.setattr(arm_events_router, "get_db_connection", fake_db)
    monkeypatch.setattr(arm_events_router, "_record", fake_record)

    app = FastAPI()
    app.include_router(arm_events_router.router)
    client = TestClient(app)

    body = json.dumps(
        {
            "id": "evt_oferta_1",
            "tipo": "ofertas_actualizadas",
            "tenantId": "casa-electro-andina-4215",
            "datos": {"accion": "creada", "ofertaId": 1},
        }
    ).encode("utf-8")
    ts = str(int(time.time()))
    sig = (
        "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    )

    resp = client.post(
        "/arm/events",
        content=body,
        headers={
            "X-Arm-Delivery-Id": "evt_oferta_1",
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": sig,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cache_invalidated"
    assert invalidadas == [("casa-electro-andina-4215", "catalogo")]


# 13. Ficha de producto con oferta (mostrar_productos) muestra precio tachado
async def test_13_ficha_producto_con_oferta_muestra_precio_tachado() -> None:
    arm = Arm()
    arm.catalogo = [LICUADORA]
    claude = Claude(
        herramienta("mostrar_productos", ids=["EL-010"]),
        texto("Aquí tiene la licuadora en oferta.\n\n¿Desea llevarla?"),
    )
    out = await turno(claude, arm, "muéstrame la licuadora")
    assert not out["used_fallback"]
    assert "~Bs 450,00~" in out["reply_text"]
    assert "Bs 382,50" in out["reply_text"]
    assert "15% menos" in out["reply_text"]


def test_pedido_con_delivery_sin_cotizar_no_dice_total_con_delivery() -> None:
    from nova.agente import vistas

    bloque = vistas.pedido_creado("P-0007", [], 586.5, "delivery", True)
    assert "Total con delivery" not in bloque
    assert "Total de productos: Bs 586,50" in bloque
    assert "se cotiza" in bloque
